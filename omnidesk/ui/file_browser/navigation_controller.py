"""Navigation, refresh, selection restore, and view-mode orchestration."""

from __future__ import annotations

import logging
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from PyQt6.QtCore import QItemSelection, QItemSelectionModel, QModelIndex, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices, QKeyEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QWidget,
)

from ..file_browser_helpers import deletion_replacement_path
from ..file_browser_navigation import (
    DirectoryFingerprint,
    ViewPosition,
    directory_fingerprint,
    directory_fingerprint_changed,
    navigation_history_step,
    navigation_key,
    navigation_target,
    path_to_focus_after_go_up,
    same_navigation_path,
    should_record_history,
)
from ..file_browser_selection import has_selection_path_in_directory
from .selection_restore_controller import SelectionRestoreController
from .settled_scroll_controller import SettledScrollController
from .sort_model import SortedFileSystemModel
from .sort_refresh_controller import SortRefreshController
from .tag_panel import TagPanel
from .view_mode_controller import ViewModeController
from .views import _FileTileView, _FileTreeView

logger = logging.getLogger(__name__)


_NavigationMixinBase = QWidget if TYPE_CHECKING else object


class FileBrowserNavigationMixin(_NavigationMixinBase):
    if TYPE_CHECKING:
        # FileBrowserTab本体や他Mixinが用意する属性/メソッドの型宣言。
        DEFAULT_NAME_COLUMN_WIDTH: ClassVar[int]
        MEDIA_MIN_COUNT: ClassVar[int]
        MEDIA_RATIO_THRESHOLD: ClassVar[float]
        MEDIA_SCAN_LIMIT: ClassVar[int]
        _bound_selection_model: QItemSelectionModel | None
        _current_directory_fingerprint: DirectoryFingerprint | None
        _current_directory_has_local_changes: bool
        _current_path: Path
        _deferred_refresh_target: Path | None
        _deferred_refresh_timer: QTimer
        _forward_history: list[Path]
        _has_loaded_root: bool
        _header: QHeaderView
        _model: SortedFileSystemModel
        _navigation_history: list[Path]
        _path_edit: QLineEdit
        _preserve_selection_on_refresh: bool
        _pending_view_position: ViewPosition | None
        _view_positions: dict[str, ViewPosition]
        _tag_panel: TagPanel
        _sort_refresh_controller: SortRefreshController
        _selection_restore_controller: SelectionRestoreController
        _settled_scroll_controller: SettledScrollController
        _tile_view: _FileTileView
        _tree_view: _FileTreeView
        _view_mode_controller: ViewModeController
        # pyqtSignalはクラス属性ではデスクリプタ、インスタンスではbound signalになる。
        directoryChanged: Any
        nameColumnWidthChanged: Any
        requestOpenInNewTab: Any

        def _handle_selection_changed(
            self,
            selected: QItemSelection | None = None,
            deselected: QItemSelection | None = None,
        ) -> None: ...

        def _request_status_item_counts(self, path: Path) -> None: ...

        def _restart_thumbnail_requests(self) -> None: ...

        def _schedule_select_pending_or_first_row(self) -> None: ...

        def _select_path(
            self,
            path: Path,
            scroll_hint: QAbstractItemView.ScrollHint = QAbstractItemView.ScrollHint.EnsureVisible,
            *,
            defer_settle: bool = True,
        ) -> bool: ...

        def _select_pending_path_if_ready(self) -> bool: ...

        def _selected_paths(self) -> list[Path]: ...

        def _update_action_states(self) -> None: ...

        def _update_navigation_button_states(self) -> None: ...

    def navigate_to(self, path: Path, *, from_history: bool = False) -> bool:
        """Display the given directory as the current root."""
        started_at = time.monotonic()
        logger.info("Navigation started: %s", path)
        if not path.exists():
            logger.warning("Navigation target does not exist: %s", path)
            QMessageBox.warning(self, "Cannot navigate", f"{path} does not exist.")
            return False

        current = self._current_path
        target = navigation_target(path)
        target_is_current = self._has_loaded_root and same_navigation_path(current, target)
        should_invalidate_current_preview = (
            self._has_loaded_root
            and not target_is_current
            and (
                self._current_directory_has_local_changes
                or directory_fingerprint_changed(current, self._current_directory_fingerprint)
            )
        )
        if should_invalidate_current_preview:
            self._model.invalidate_folder_thumbnail_preview(current)
        if self._has_loaded_root and should_record_history(
            current, target, from_history=from_history
        ):
            self._navigation_history.append(current)
            self._forward_history.clear()

        if not target_is_current:
            self._remember_view_position(current)
            self._pending_view_position = (
                self._view_positions.get(navigation_key(target)) if from_history else None
            )
            pending = self._pending_selection_path
            if pending is not None and not same_navigation_path(pending.parent, target):
                # 絞り込みなどで選べないまま残った、別フォルダの選択待ちを持ち越さない。
                # 残すと、移動先で先頭の項目が選ばれなくなる。
                self._selection_restore_controller.clear_pending()

        self._current_path = target
        if not target_is_current:
            self._current_directory_has_local_changes = False
        if not target_is_current or self._current_directory_fingerprint is None:
            self._current_directory_fingerprint = directory_fingerprint(target)
        self._has_loaded_root = True
        self._path_edit.setText(str(target))

        # 移動先のタグ条件は、行が並ぶ前に決めておく（後からだと並べ直しになる）。
        self._tag_panel.navigated()
        root_index = self._model.setRootPath(str(target))
        self._tree_view.setRootIndex(root_index)
        self._tile_view.setRootIndex(root_index)
        self._update_media_mode(target, select_default=False)
        self._configure_header_sections()
        self._apply_name_column_width()
        self._connect_selection_signals()
        self.directoryChanged.emit(target)

        deferred_selection = from_history and self._pending_selection_path is not None
        if self._restore_view_position():
            pass
        elif deferred_selection:
            self._schedule_select_pending_or_first_row()
        else:
            self._select_pending_or_first_row()

        self._restart_thumbnail_requests()  # ナビゲート後にサムネイル要求を再開
        self._update_navigation_button_states()
        logger.info(
            "Navigation finished: %s elapsed_ms=%d",
            target,
            round((time.monotonic() - started_at) * 1000),
        )
        return True

    def _remember_view_position(self, directory: Path) -> None:
        """離れるフォルダのスクロール位置と選択を覚える。"""
        if not self._has_loaded_root or not self._model.rowCount():
            return
        view = self._active_view()
        scroll_bar, viewport = view.verticalScrollBar(), view.viewport()
        assert scroll_bar is not None and viewport is not None
        self._view_positions[navigation_key(directory)] = ViewPosition(
            scroll=scroll_bar.value(),
            width=viewport.width(),
            tile=view is self._tile_view,
            selected=self._selected_index_path(),
        )

    def _restore_view_position(self) -> bool:
        """覚えたスクロール位置と選択を戻す。まだ行が無ければ保留を続ける。

        表示形式や幅が変わっていたら同じ値でも別の場所になるので、既存の
        「開いていた項目を中央へ寄せる」復元に任せる。
        """
        position = self._pending_view_position
        if position is None or not self._model.rowCount():
            return False
        self._pending_view_position = None
        view = self._active_view()
        scroll_bar, viewport = view.verticalScrollBar(), view.viewport()
        assert scroll_bar is not None and viewport is not None
        # 幅はスクロールバーの有無で変わるので、配置し終えてから比べる。
        if view is self._tile_view:
            self._tile_view.layout_all()
        else:
            self._tree_view.doItemsLayout()  # pyright: ignore[reportAttributeAccessIssue]
        if position.tile != (view is self._tile_view):
            return False
        if position.tile and position.width != viewport.width():
            return False
        selected = self._pending_selection_path or position.selected
        self._selection_restore_controller.clear_pending()
        if selected is None or not self._select_path(selected):
            self._select_first_row()
        # 前の復元が残した「中央へ寄せる」再試行に、戻した位置を上書きさせない。
        self._settled_scroll_controller.cancel()
        scroll_bar.setValue(position.scroll)
        current = view.currentIndex()
        if current.isValid() and not view.visualRect(current).intersects(viewport.rect()):
            view.scrollTo(current)
        return True

    def _apply_tag_filter(self, names: set[str] | None) -> None:
        """タグ条件を一覧へ反映し、作り直しで失われる選択と位置を戻す。"""
        current = self._selected_index_path()
        selected = self._selected_paths()
        if not self._model.set_tag_names(names):
            return
        self._restart_thumbnail_requests()
        if not self._model.rowCount() or self._restore_view_position():
            return
        center = QAbstractItemView.ScrollHint.PositionAtCenter
        pending = self._pending_selection_path
        self._selection_restore_controller.clear_pending()
        # 複数選択は利用者が選んだものなので、残っている選択待ちより優先する。
        if pending is not None and len(selected) <= 1 and self._select_path(pending, center):
            return
        if self._selection_restore_controller.select_paths(selected, current, center):
            return
        if current is None or not self._select_path(current, center):
            self._select_first_row()

    def current_path(self) -> Path:
        return self._current_path

    def refresh(self, *, force: bool = False) -> None:
        """Refresh the current directory view.

        ``force=True`` はユーザーによる明示的な再読込（F5 / Reload ボタン）専用で、
        ディレクトリを走査し直す。走査はワーカースレッドで行い、結果は差分で
        反映されるので、選択もスクロール位置も保たれる。

        ファイル操作（削除・コピー・移動・リネーム）の完了後は既定の
        ``force=False`` で呼ぶこと。モデルはディレクトリを監視しており、消えた行・
        増えた行は自動で反映される。ここで必要なのは、失敗サムネイルの再試行と
        選択の復元だけ。
        """
        # 明示的な refresh では、以前失敗したサムネイル（一時的にロックされていた
        # ファイルなど）を再試行する。これをしないとモデルの寿命の間ずっと空のままになる。
        self._model.forget_failed_thumbnails()
        selected = self._selected_index_path()
        preserve_selection = self._preserve_selection_on_refresh
        if (
            preserve_selection
            and selected
            and self._pending_selection_path is None
            and has_selection_path_in_directory(selected, self._current_path)
        ):
            self._pending_selection_path = selected
            self._pending_selection_scroll_hint = QAbstractItemView.ScrollHint.EnsureVisible
        self._sort_refresh_controller.begin_refresh_sort(self._pending_selection_path or selected)
        target = self._current_path
        if force:
            # 走査はワーカースレッドで走る。並べ替えと選択復元は、走査結果が
            # モデルへ反映されてから（directoryLoaded を受けてから）行う。
            # タイマーは、通知が来なかった場合に保留を残さないための保険。
            self._deferred_refresh_target = target
            self._deferred_refresh_timer.start()
            self._model.rescan()
            return
        self._complete_refresh(target, force=False)

    def _complete_deferred_refresh(self) -> None:
        """走査結果が反映されたので、明示的な再読込の仕上げを行う。

        呼び出し元は ``directoryLoaded`` だけ。時間切れの経路とは分ける
        （:meth:`_abort_deferred_refresh` 参照）。
        """
        target = self._deferred_refresh_target
        self._deferred_refresh_target = None
        if target is None:
            return
        self._deferred_refresh_timer.stop()
        # 遅延経路へ来るのは force=True のときだけ（走査を投げた直後）。
        self._complete_refresh(target, force=True)

    def _abort_deferred_refresh(self) -> None:
        """完了通知が届かないまま時間切れになった再読込を、保留ごと取り下げる。

        ここで仕上げてしまうと、単に走査が遅いだけのとき（UNC、スピンダウンした
        外付けドライブ、一時的に遅いファイルサーバー）に、古い一覧のまま並べ替えと
        選択復元が走る。しかもそのあと本当の完了通知が来ても、保留が消えているので
        もう仕上げ直せない。時間で仕上げるくらいなら、何もしないほうが安全。
        """
        if self._deferred_refresh_target is None:
            return
        logger.info(
            "再読込の完了通知が届かないまま時間切れになりました: %s",
            self._deferred_refresh_target,
        )
        self._deferred_refresh_target = None
        self._sort_refresh_controller.cancel()

    def _complete_refresh(self, target: Path, *, force: bool = False) -> None:
        if target != self._current_path:
            self._sort_refresh_controller.cancel()
            return
        self._select_pending_path_if_ready()
        self._sort_current_directory(reason="refresh-forced" if force else "refresh-in-place")
        self._schedule_refresh_sort()

    def go_back(self) -> None:
        """Navigate to the previous directory in this tab's history."""
        step = navigation_history_step(
            self._navigation_history,
            self._forward_history,
            self._current_path,
            direction="back",
        )
        if step is None:
            return
        previous_path = self._current_path
        old_pending = self._pending_selection_path
        old_scroll_hint = self._pending_selection_scroll_hint
        if has_selection_path_in_directory(previous_path, step.target):
            self._pending_selection_path = previous_path
            self._pending_selection_scroll_hint = QAbstractItemView.ScrollHint.PositionAtCenter
        if self.navigate_to(step.target, from_history=True):
            self._navigation_history = step.back_history
            self._forward_history = step.forward_history
            self._update_navigation_button_states()
            self.focus_view()
        else:
            self._pending_selection_path = old_pending
            self._pending_selection_scroll_hint = old_scroll_hint

    def go_forward(self) -> None:
        """Navigate to the next directory in this tab's history."""
        step = navigation_history_step(
            self._navigation_history,
            self._forward_history,
            self._current_path,
            direction="forward",
        )
        if step is None:
            return
        if self.navigate_to(step.target, from_history=True):
            self._navigation_history = step.back_history
            self._forward_history = step.forward_history
            self._update_navigation_button_states()
            self.focus_view()

    def go_up(self) -> None:
        """Navigate to the parent directory."""

        target = path_to_focus_after_go_up(self._current_path)
        if target is None:
            return
        parent, path_to_focus = target
        old_pending = self._pending_selection_path
        old_scroll_hint = self._pending_selection_scroll_hint
        self._pending_selection_path = path_to_focus
        self._pending_selection_scroll_hint = QAbstractItemView.ScrollHint.PositionAtCenter
        if self.navigate_to(parent, from_history=True):
            self.focus_view()
        else:
            self._pending_selection_path = old_pending
            self._pending_selection_scroll_hint = old_scroll_hint

    def focus_view(self) -> None:
        self._active_view().setFocus(Qt.FocusReason.OtherFocusReason)

    def set_name_column_width(self, width: int | None) -> None:
        """Apply a new preferred width to the name column."""
        self._view_mode_controller.set_name_column_width(width)

    def name_column_width(self) -> int:
        return self._view_mode_controller.name_column_width

    # ------------------------------------------------------------------

    def _on_directory_loaded(self, _: str) -> None:
        # 明示的な再読込（F5）は、走査結果が反映されたこの時点で仕上げる。
        # 時間で待つと、走査が遅いときに古い一覧のまま並べ替えと選択復元が走る。
        if self._deferred_refresh_target is not None:
            self._complete_deferred_refresh()
        self._request_status_item_counts(self._current_path)
        self._update_media_mode(self._current_path, select_default=False)

        deferred_selection = self._selection_restore_controller.is_scheduled()
        if not self._restore_view_position() and not deferred_selection:
            self._select_pending_or_first_row()

        self._configure_header_sections()
        self._apply_name_column_width()

    def _handle_index_activated(self, index: QModelIndex) -> None:
        # 行が消えた直後などに古いインデックスが届くと、モデルは空パスを返す。
        # ``Path("")`` は "." になり、そのまま開くとカレントディレクトリ
        # （インストール先）がエクスプローラーで開いてしまうので、ここで弾く。
        raw_path = self._model.filePath(index)
        if not raw_path:
            logger.debug("活性化されたインデックスにパスがありません: row=%s", index.row())
            return
        file_info = self._model.fileInfo(index)
        target = Path(file_info.absoluteFilePath())
        if file_info.isDir():
            if self.navigate_to(target):
                self.focus_view()
        else:
            self._open_file(target)

    def _handle_section_resized(self, logical_index: int, _: int, new_size: int) -> None:
        self._view_mode_controller.handle_section_resized(logical_index, new_size)

    # ------------------------------------------------------------------
    # QWidget overrides
    # ------------------------------------------------------------------
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        logger.debug("keyPressEvent key=%s modifiers=%s", event.key(), event.modifiers())
        # Ctrl+Enter で選択中のフォルダを新しいタブで開く
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            logger.debug("Ctrl+Enter detected")
            selected = self._selected_index_path()
            if selected and selected.is_dir():
                self.requestOpenInNewTab.emit(selected)
                return
        super().keyPressEvent(event)

    def _active_view(self) -> QAbstractItemView:
        return self._view_mode_controller.active_view()

    def _apply_name_column_width(self) -> None:
        self._view_mode_controller.apply_name_column_width()

    def set_sort_mode(self, mode: str) -> None:
        """名前順/拡張子順を切り替え、選択を見やすい位置へ保つ。"""
        if not self._sort_refresh_controller.set_sort_mode(mode):
            return
        selected = self._selected_index_path()
        if selected is not None:
            self._select_path(selected, QAbstractItemView.ScrollHint.PositionAtCenter)

    def sort_mode(self) -> str:
        return self._sort_refresh_controller.sort_mode()

    def _sort_current_directory(self, *, reason: str) -> None:
        self._sort_refresh_controller.sort_current_directory(reason=reason)

    def _schedule_refresh_sort(self) -> None:
        controller = getattr(self, "_sort_refresh_controller", None)
        if controller is not None:
            controller.schedule_refresh_sort()

    def _apply_refresh_sort(self) -> None:
        self._sort_refresh_controller.apply_refresh_sort()

    def _can_restore_refresh_selection(self, path: Path) -> bool:
        return self._sort_refresh_controller.can_restore_refresh_selection(path)

    @property
    def _refresh_sort_active(self) -> bool:
        return self._sort_refresh_controller.active

    @_refresh_sort_active.setter
    def _refresh_sort_active(self, value: bool) -> None:
        self._sort_refresh_controller.active = value

    @property
    def _refresh_sort_retries(self) -> int:
        return self._sort_refresh_controller.retries

    @_refresh_sort_retries.setter
    def _refresh_sort_retries(self, value: int) -> None:
        self._sort_refresh_controller.retries = value

    @property
    def _refresh_selection_path(self) -> Path | None:
        return self._sort_refresh_controller.selection_path

    @_refresh_selection_path.setter
    def _refresh_selection_path(self, value: Path | None) -> None:
        self._sort_refresh_controller.selection_path = value

    def _defer_settled_scroll(
        self,
        path: Path,
        scroll_hint: QAbstractItemView.ScrollHint,
    ) -> None:
        self._settled_scroll_controller.defer(path, scroll_hint)

    def _schedule_settled_scroll(self) -> None:
        self._settled_scroll_controller.schedule()

    def _apply_settled_scroll(self) -> None:
        self._settled_scroll_controller.apply()

    def _can_apply_settled_scroll(self, path: Path) -> bool:
        return self._settled_scroll_controller.can_apply(path)

    @property
    def _settled_scroll_path(self) -> Path | None:
        """既存API互換のためコントローラの保留パスを公開する。"""
        return self._settled_scroll_controller.path

    @_settled_scroll_path.setter
    def _settled_scroll_path(self, path: Path | None) -> None:
        self._settled_scroll_controller.path = path

    @property
    def _settled_scroll_hint(self) -> QAbstractItemView.ScrollHint:
        """既存API互換のためコントローラのスクロール指定を公開する。"""
        return self._settled_scroll_controller.scroll_hint

    @_settled_scroll_hint.setter
    def _settled_scroll_hint(self, hint: QAbstractItemView.ScrollHint) -> None:
        self._settled_scroll_controller.scroll_hint = hint

    @property
    def _settled_scroll_retries(self) -> int:
        """既存API互換のためコントローラの残試行回数を公開する。"""
        return self._settled_scroll_controller.retries

    @_settled_scroll_retries.setter
    def _settled_scroll_retries(self, retries: int) -> None:
        self._settled_scroll_controller.retries = retries

    def _configure_header_sections(self) -> None:
        self._view_mode_controller.configure_header_sections()

    def _selected_index_path(self) -> Path | None:
        selection_model = self._active_view().selectionModel()
        if not selection_model:
            return None
        index = selection_model.currentIndex()
        if not index.isValid():
            return None
        file_info = self._model.fileInfo(index)
        return Path(file_info.absoluteFilePath())

    def _select_first_row(self) -> None:
        view = self._active_view()
        model = view.model()
        if not model:
            return
        selection_model = view.selectionModel()
        # フラットなモデルなので、ルートインデックスは常に不正値（＝トップレベル）。
        root_index = view.rootIndex()
        if selection_model:
            first_index = model.index(0, 0, root_index)
            if first_index.isValid():
                selection_model.setCurrentIndex(
                    first_index,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect,
                )

    def _select_pending_or_first_row(self) -> None:
        self._selection_restore_controller.select_pending_or_first_row()

    @property
    def _pending_selection_path(self) -> Path | None:
        """既存API互換のためコントローラの保留パスを公開する。"""
        return self._selection_restore_controller.pending_path

    @_pending_selection_path.setter
    def _pending_selection_path(self, path: Path | None) -> None:
        self._selection_restore_controller.pending_path = path

    @property
    def _pending_selection_scroll_hint(self) -> QAbstractItemView.ScrollHint:
        """既存API互換のためコントローラのスクロール指定を公開する。"""
        return self._selection_restore_controller.scroll_hint

    @_pending_selection_scroll_hint.setter
    def _pending_selection_scroll_hint(self, hint: QAbstractItemView.ScrollHint) -> None:
        self._selection_restore_controller.scroll_hint = hint

    def _has_current_selection_in_current_directory(self) -> bool:
        selection_model = self._active_view().selectionModel()
        if not selection_model:
            return False
        index = selection_model.currentIndex()
        if not index.isValid():
            return False
        return has_selection_path_in_directory(
            Path(self._model.filePath(index)), self._current_path
        )

    def _selection_path_before_deleted_items(self, deleted_paths: list[Path]) -> Path | None:
        view = self._active_view()
        model = view.model()
        selection_model = view.selectionModel()
        if not model or not selection_model:
            return None

        root_index = view.rootIndex()
        selected_rows = {
            index.siblingAtColumn(0).row()
            for index in selection_model.selectedRows() or selection_model.selectedIndexes()
            if index.isValid()
        }
        if not selected_rows:
            return None

        def path_at(row: int) -> Path | None:
            index = model.index(row, 0, root_index)
            if not index.isValid():
                return None
            return Path(self._model.filePath(index))

        return deletion_replacement_path(
            path_at,
            model.rowCount(root_index),
            selected_rows,
            deleted_paths,
        )

    def _connect_selection_signals(self) -> None:
        view = self._active_view()
        selection_model = view.selectionModel()
        if not selection_model:
            return
        if self._bound_selection_model is selection_model:
            return
        if self._bound_selection_model is not None:
            with suppress(TypeError):
                self._bound_selection_model.currentChanged.disconnect(self._handle_current_changed)
            with suppress(TypeError):
                self._bound_selection_model.selectionChanged.disconnect(
                    self._handle_selection_changed
                )
        self._bound_selection_model = selection_model
        selection_model.currentChanged.connect(self._handle_current_changed)
        selection_model.selectionChanged.connect(self._handle_selection_changed)
        self._update_action_states()

    def _handle_current_changed(self, current: QModelIndex, _: QModelIndex) -> None:
        file_info = self._model.fileInfo(current)
        if file_info.isDir():
            self.directoryChanged.emit(Path(file_info.absoluteFilePath()))

    def _open_file(self, path: Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ------------------------------------------------------------------
    def _update_media_mode(self, directory: Path, *, select_default: bool = True) -> None:
        self._view_mode_controller.update_media_mode(
            directory,
            select_default=select_default,
        )

    def _apply_media_mode(self, *, select_default: bool = True) -> None:
        self._view_mode_controller.apply_media_mode(select_default=select_default)

    def _handle_view_toggle_clicked(self) -> None:
        self._view_mode_controller.handle_view_toggle_clicked()

    def _update_view_toggle_button(self) -> None:
        self._view_mode_controller.update_view_toggle_button()

    def _calculate_grid_size(self, edge: int) -> QSize:
        return self._view_mode_controller.calculate_grid_size(edge)

    def _is_media_heavy(self, directory: Path) -> bool:
        return self._view_mode_controller.is_media_heavy(directory)

    @property
    def _media_icon_mode(self) -> bool:
        return self._view_mode_controller.media_icon_mode

    @_media_icon_mode.setter
    def _media_icon_mode(self, value: bool) -> None:
        self._view_mode_controller.media_icon_mode = value

    @property
    def _manual_media_mode(self) -> bool | None:
        return self._view_mode_controller.manual_media_mode

    @_manual_media_mode.setter
    def _manual_media_mode(self, value: bool | None) -> None:
        self._view_mode_controller.manual_media_mode = value

    @property
    def _name_column_width(self) -> int:
        return self._view_mode_controller.name_column_width

    @_name_column_width.setter
    def _name_column_width(self, value: int) -> None:
        self._view_mode_controller.name_column_width = value
