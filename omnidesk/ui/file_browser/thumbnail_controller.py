"""Thumbnail scheduling and visible-index helpers for the file browser tab."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QModelIndex, QPoint
from PyQt6.QtGui import QCloseEvent, QResizeEvent
from PyQt6.QtWidgets import QListView, QTreeView, QWidget

from ..file_browser_background import FileBrowserThumbnailScheduler
from ..file_browser_visible import index_identity, tile_probe_points, tile_probe_step
from ..file_operation_jobs import FileOperationJob
from .selection_restore_controller import SelectionRestoreController
from .settled_scroll_controller import SettledScrollController
from .sort_model import SortedFileSystemModel
from .sort_refresh_controller import SortRefreshController

if TYPE_CHECKING:
    from PyQt6.QtCore import QTimer

    from .views import _FileTileView, _FileTreeView

logger = logging.getLogger(__name__)


_ThumbnailMixinBase = QWidget if TYPE_CHECKING else object


class FileBrowserThumbnailMixin(_ThumbnailMixinBase):
    if TYPE_CHECKING:
        from .tag_panel import TagPanel

        _tag_panel: TagPanel
        # FileBrowserTab本体や他Mixinが用意する属性/メソッドの型宣言。
        _current_path: Path
        _deferred_refresh_target: Path | None
        _deferred_refresh_timer: QTimer
        _file_operation_completions: dict[int, object]
        _file_operation_jobs: list[FileOperationJob]
        _file_operation_requested_at: dict[int, float]
        _file_operation_requests: dict[int, object]
        _pending_rows_changed_since: float | None
        _is_active: bool
        _is_scrolling_for_thumbnails: bool
        _model: SortedFileSystemModel
        _sort_refresh_controller: SortRefreshController
        _selection_restore_controller: SelectionRestoreController
        _settled_scroll_controller: SettledScrollController
        _thumbnail_scheduler: FileBrowserThumbnailScheduler
        _tile_view: _FileTileView
        _tree_view: _FileTreeView

        def _active_view(self) -> QListView | QTreeView: ...

        def _request_status_item_counts(self, path: Path) -> None: ...

        def _deactivate_status_item_counts(self) -> None: ...

        def _resume_status_item_counts(self) -> None: ...

        def _shutdown_status_item_counts(self) -> None: ...

        def _schedule_refresh_sort(self) -> None: ...

        def _schedule_settled_scroll(self) -> None: ...

    def activate(self) -> None:
        """Start visible-item thumbnail work when this tab becomes active."""
        if self._is_active:
            return
        logger.debug("Activating tab for %s", self._current_path)
        self._is_active = True
        # 非アクティブ中に外で変わっているかもしれないので、監視を戻して読み直す。
        self._model.resume_watching()
        self._model.rescan()
        self._restart_thumbnail_requests()
        self._resume_status_item_counts()

    def deactivate(self) -> None:
        """Stop visible-item thumbnail work when this tab becomes inactive."""
        if not self._is_active:
            return
        logger.debug("Deactivating tab for %s", self._current_path)
        self._is_active = False
        self.cancel_inactive_tab_work()

    def cancel_inactive_tab_work(self) -> None:
        """Cancel work that is only useful while this tab is visible."""
        self._thumbnail_scheduler.cancel()
        self._model.cancel_background_work()
        # 見えていないタブのディレクトリを監視し続ける理由はない。再走査も止まる。
        self._model.stop_watching()
        self._deactivate_status_item_counts()

    def cancel_all_work_for_shutdown(self) -> None:
        """Cancel all work owned by this tab during shutdown or disposal."""
        self.cancel_inactive_tab_work()
        self._model.shutdown_background_work()
        self._tag_panel.cancel.set()
        self._shutdown_status_item_counts()
        self._selection_restore_controller.cancel()
        self._settled_scroll_controller.cancel()
        self._sort_refresh_controller.cancel()
        self._deferred_refresh_timer.stop()
        self._deferred_refresh_target = None
        for job in self._file_operation_jobs:
            job.cancel()
        self._file_operation_jobs.clear()
        self._file_operation_requested_at.clear()
        self._file_operation_requests.clear()
        self._pending_rows_changed_since = None
        # 完了通知が遅れて届いても、破棄中のタブへ反映しない。
        self._file_operation_completions.clear()

    def cancel_background_work(self) -> None:
        """Deprecated: shutdown-only cancellation. Do not use for tab deactivation."""
        self.cancel_all_work_for_shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        self.cancel_all_work_for_shutdown()
        super().closeEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        """ウィンドウサイズが変更されたときに呼び出される"""
        # 親クラスの元のリサイズ処理を必ず呼び出す
        # スクロール時と同じタイマーを開始し、可視範囲のサムネイル要求をスケジュールする
        super().resizeEvent(event)
        if self._is_active:  # アクティブなタブだけがリサイズに応答
            self._restart_thumbnail_requests()
            logger.debug("Resize event restarted thumbnail requests")

    def _on_layout_changed(self) -> None:
        """Restart visible thumbnail requests after model layout changes."""
        self._schedule_settled_scroll()
        self._schedule_refresh_sort()
        self._restart_thumbnail_requests()

    def _on_rows_inserted(self, parent: QModelIndex, first: int, last: int) -> None:
        _ = parent
        self._log_file_operation_rows_applied("inserted", last - first + 1)
        self._on_model_rows_changed()

    def _on_rows_removed(self, parent: QModelIndex, first: int, last: int) -> None:
        _ = parent
        self._log_file_operation_rows_applied("removed", last - first + 1)
        self._on_model_rows_changed()

    def _log_file_operation_rows_applied(self, change: str, rows: int) -> None:
        """ファイル操作を確定してから、行が実際に増減するまでの時間を記録する。

        refresh がモデルを作り直さなくなったため、行の増減は
        ``QFileSystemWatcher`` の通知と、それを受けた ``QFileSystemModel`` の
        ディレクトリ再走査を待つ。ユーザーが見ている「OKを押してから反映されるまで」は
        この時間なので、基準は操作の起点に置いてある。

        ``FileOperationJob`` が出す ``queue_wait_ms`` / ``work_ms`` と突き合わせると、
        待ちの正体が切り分けられる。

        * ``applied_ms`` ≒ ``queue_wait_ms + work_ms`` → 実処理（ゴミ箱移動など）が遅い
        * ``applied_ms`` がそれより大きい → 監視の通知とディレクトリ再走査が遅い
        """
        since = self._pending_rows_changed_since
        if since is None:
            return
        self._pending_rows_changed_since = None
        logger.info(
            "ファイル操作の行反映: change=%s rows=%d applied_ms=%d",
            change,
            rows,
            round((time.monotonic() - since) * 1000),
        )

    def _on_model_rows_changed(self) -> None:
        """行の増減後に、現在の描画領域をサムネイル対象として再評価する。"""
        self._schedule_settled_scroll()
        self._schedule_refresh_sort()
        self._restart_thumbnail_requests()

    def _on_scroll(self) -> None:
        if not hasattr(self, "_thumbnail_scheduler"):
            return
        self._thumbnail_scheduler.handle_scroll()

    def _restart_thumbnail_requests(self) -> None:
        """Manually trigger a re-evaluation of visible items for thumbnail requests."""
        if not hasattr(self, "_thumbnail_scheduler"):
            return
        self._thumbnail_scheduler.restart()

    def _request_settled_thumbnails(self) -> None:
        if not hasattr(self, "_thumbnail_scheduler"):
            return
        self._set_thumbnail_scrolling(False)
        self._request_visible_thumbnails(scrolling=False)

    def _request_visible_thumbnails(self, *, scrolling: bool = False) -> None:
        if not hasattr(self, "_thumbnail_scheduler"):
            return
        self._thumbnail_scheduler.request_visible(scrolling=scrolling)

    def _set_thumbnail_scrolling(self, scrolling: bool) -> None:
        self._is_scrolling_for_thumbnails = scrolling

    def _request_visible_thumbnail_batch(self, scrolling: bool) -> int:
        view = self._active_view()
        if not view:
            return 0

        visible_indexes: list[QModelIndex] = []
        if isinstance(view, QTreeView):
            visible_indexes = self._visible_tree_indexes(view)
        elif isinstance(view, QListView):
            visible_indexes = self._visible_tile_indexes(view)

        request_limit = 6
        requested = self._model.set_visible_thumbnail_targets(
            visible_indexes,
            request_limit=request_limit,
            allow_folder_preview=not scrolling,
        )
        return requested

    def _visible_tree_indexes(self, view: QTreeView) -> list[QModelIndex]:
        indexes: list[QModelIndex] = []
        viewport = view.viewport()
        assert viewport is not None
        height = max(1, view.sizeHintForRow(0))
        y = 0
        seen_rows: set[int] = set()
        while y < viewport.height():
            index = view.indexAt(QPoint(0, y))
            if index.isValid() and index.row() not in seen_rows:
                seen_rows.add(index.row())
                indexes.append(index.siblingAtColumn(0))
            y += height
        bottom = view.indexAt(QPoint(0, max(0, viewport.height() - 1)))
        if bottom.isValid() and bottom.row() not in seen_rows:
            indexes.append(bottom.siblingAtColumn(0))
        return indexes

    def _visible_tile_indexes(self, view: QListView) -> list[QModelIndex]:
        indexes: list[QModelIndex] = []
        viewport = view.viewport()
        assert viewport is not None
        rect = viewport.rect()
        # QListView::indexAt only returns an item when the probe point is inside
        # the painted item rect. A tile-sized stride can skip every item if the
        # probes fall in gutters, so use a small viewport-local stride instead
        # of scanning model rows.
        step = tile_probe_step(view.iconSize().width())
        seen: set[tuple[int, int, int]] = set()

        for point in tile_probe_points(rect, step):
            index = view.indexAt(point)
            if index.isValid():
                key = index_identity(index.row(), index.column(), index.internalId())
                if key not in seen:
                    seen.add(key)
                    indexes.append(index.siblingAtColumn(0))
        return indexes

    def _handle_thumbnail_updated(self, index: QModelIndex) -> None:
        """Force repaint when a thumbnail icon is ready."""
        for view in (self._tile_view, self._tree_view):
            rect = view.visualRect(index)
            if rect.isValid():
                viewport = view.viewport()
                assert viewport is not None
                viewport.update(rect)
