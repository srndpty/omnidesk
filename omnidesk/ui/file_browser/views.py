"""Tree and tile views used by the file browser tab."""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path
from typing import Literal, Protocol, cast

from PyQt6.QtCore import (
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    Qt,
    QUrl,
)
from PyQt6.QtGui import QDrag, QKeyEvent, QResizeEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QListView,
    QRubberBand,
    QTreeView,
    QWidget,
)

from ..file_browser_drop import (
    drop_action_for_modifiers,
    drop_target_directory,
    local_paths_from_urls,
    should_move_from_drop_action,
)
from ..file_browser_selection import rubber_band_intersecting_rows, rubber_band_target_rows
from ..file_browser_visible import visible_row_range
from .delegates import _DropTargetItemDelegate, _TwoLineTileNameDelegate
from .layout_update_guard import LayoutUpdateGuard
from .scroll_keeper import BatchedLayoutScrollKeeper, ResizeScrollAnchor
from .sort_model import SortedFileSystemModel

logger = logging.getLogger(__name__)
_ClipboardVisualMode = Literal["copy", "move"]


def select_only(view: QAbstractItemView, index: QModelIndex) -> None:
    """``index`` の項目だけを選び、現在項目にする。

    リスト表示のクリックは行全体を選ぶ。ここで名前列だけを選ぶと、続けて
    Ctrl+クリックしたときに ``selectedRows()`` から漏れ、操作の対象から外れる。
    """
    selection_model = view.selectionModel()
    if selection_model is None:
        return
    flags = QItemSelectionModel.SelectionFlag.ClearAndSelect
    if view.selectionBehavior() == QAbstractItemView.SelectionBehavior.SelectRows:
        flags |= QItemSelectionModel.SelectionFlag.Rows
    selection_model.setCurrentIndex(index, flags)


class _FileBrowserViewHost(Protocol):
    """ビューがFileBrowserTabへ要求する最小インターフェース。"""

    _current_path: Path
    _model: SortedFileSystemModel

    def _clipboard_visual_mode_for_index(
        self, index: QModelIndex
    ) -> _ClipboardVisualMode | None: ...

    def _handle_external_drop(
        self,
        paths: list[Path],
        target_dir: Path,
        move: bool,
        *,
        select_after: list[Path] | None = None,
    ) -> bool: ...

    def _paths_from_indexes(self, indexes: list[QModelIndex]) -> list[Path]: ...

    def _show_context_menu(self, view: QAbstractItemView, point: QPoint) -> None: ...

    def go_back(self) -> None: ...

    def go_forward(self) -> None: ...


NAVIGATION_SELECTION_KEYS = {
    Qt.Key.Key_Up,
    Qt.Key.Key_Down,
    Qt.Key.Key_Left,
    Qt.Key.Key_Right,
}

NAVIGATION_CURSOR_ACTIONS = {
    Qt.Key.Key_Up: QAbstractItemView.CursorAction.MoveUp,
    Qt.Key.Key_Down: QAbstractItemView.CursorAction.MoveDown,
    Qt.Key.Key_Left: QAbstractItemView.CursorAction.MoveLeft,
    Qt.Key.Key_Right: QAbstractItemView.CursorAction.MoveRight,
}

# Home/End は行番号を直接指定して動かす。``QListView`` は ``Batched`` レイアウトだと
# ``MoveEnd`` に対して「モデルの最終行」ではなく「そこまでにレイアウト済みの最終行」
# （``batchStartRow() - 1``）を返すため、大きなフォルダを開いた直後に End を押すと
# 末尾ではなくバッチ境界（既定で128行目）へ飛んでしまう。
NAVIGATION_EDGE_KEYS = {
    Qt.Key.Key_Home: 0,
    Qt.Key.Key_End: -1,
}


def navigation_edge_row(key: int, row_count: int) -> int | None:
    """Home/End が指す行番号を返す。対象外のキーや空のビューでは ``None``。"""
    offset = NAVIGATION_EDGE_KEYS.get(Qt.Key(key))
    if offset is None or row_count <= 0:
        return None
    return 0 if offset == 0 else row_count - 1


def navigation_event_without_control(event: QKeyEvent) -> QKeyEvent | None:
    """Return an equivalent navigation key event with Ctrl stripped."""
    if event.key() not in NAVIGATION_SELECTION_KEYS:
        return None
    modifiers = event.modifiers()
    if not modifiers & Qt.KeyboardModifier.ControlModifier:
        return None
    stripped_modifiers = Qt.KeyboardModifier(
        modifiers.value & ~Qt.KeyboardModifier.ControlModifier.value
    )
    return QKeyEvent(
        event.type(),
        event.key(),
        stripped_modifiers,
        event.text(),
        event.isAutoRepeat(),
        event.count(),
    )


def navigation_cursor_action(key: int) -> QAbstractItemView.CursorAction | None:
    """Return the view cursor action for a navigation key."""
    return NAVIGATION_CURSOR_ACTIONS.get(Qt.Key(key))


class _BaseFileViewMixin:
    """Adds reusable drag-and-drop and context menu behaviours."""

    _tab: _FileBrowserViewHost

    def _init_file_view(self, tab: _FileBrowserViewHost) -> None:
        view = cast(QAbstractItemView, self)
        self._tab = tab
        self._drag_start_pos = None
        self._drag_on_item = False
        self._drag_start_path: Path | None = None
        self._drop_target_index = QModelIndex()
        view.setDragEnabled(True)
        view.setAcceptDrops(True)
        viewport = view.viewport()
        assert viewport is not None
        viewport.setAcceptDrops(True)
        view.setDropIndicatorShown(True)
        view.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        view.setDefaultDropAction(Qt.DropAction.MoveAction)
        view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        # F2 starts a rename via an explicit QAction (see FileBrowserActionsMixin),
        # so it works regardless of edit triggers. SelectedClicked additionally
        # starts a rename when an already-selected item is clicked again after the
        # double-click interval (Windows-like). DoubleClicked stays off so
        # double-clicks navigate instead of editing.
        view.setEditTriggers(QAbstractItemView.EditTrigger.SelectedClicked)
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        view.customContextMenuRequested.connect(partial(tab._show_context_menu, view))

    def selected_paths(self) -> list[Path]:
        view = cast(QAbstractItemView, self)
        selection_model = view.selectionModel()
        if not selection_model:
            return []
        rows = selection_model.selectedRows() or selection_model.selectedIndexes()
        if not rows:
            return []
        return self._tab._paths_from_indexes(rows)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.position()
            # クリックされた位置にアイテムが存在するかどうかをチェック
            index_at_pos = cast(QAbstractItemView, self).indexAt(event.position().toPoint())
            self._drag_on_item = index_at_pos.isValid()
            self._drag_start_path = self._path_from_index(index_at_pos)
        super().mousePressEvent(event)  # type: ignore[attr-defined]

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_start_pos is not None:
            distance = (event.position() - self._drag_start_pos).manhattanLength()
            if not self._drag_on_item:
                super().mouseMoveEvent(event)  # type: ignore[attr-defined]
                return
            if distance < QApplication.startDragDistance():
                event.accept()
                return
            if self._drag_on_item:
                self._clear_drag_selection_artifacts()
                self.startDrag(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction)
                self._drag_start_pos = None
                self._drag_start_path = None
                return
        super().mouseMoveEvent(event)  # type: ignore[attr-defined]

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        """
        このビュー上でマウスボタンが離されたときに呼び出される。
        戻る/進むボタンを処理し、親のタブコンテナに伝える。
        """
        button = event.button()
        if button == Qt.MouseButton.BackButton:
            logger.debug("Back mouse button pressed")
            self._tab.go_back()
            event.accept()
        elif button == Qt.MouseButton.ForwardButton:
            logger.debug("Forward mouse button pressed")
            self._tab.go_forward()
            event.accept()
        else:
            super().mouseReleaseEvent(event)  # type: ignore[attr-defined]
        self._drag_start_pos = None
        self._drag_start_path = None

    def startDrag(self, supported_actions: Qt.DropAction) -> None:  # noqa: N802
        paths = self._drag_paths()
        if not paths:
            logger.debug("Ignoring drag start because no file paths are available")
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        drag = QDrag(cast(QWidget, self))
        drag.setMimeData(mime)
        default_action = Qt.DropAction.MoveAction
        drag.exec(
            Qt.DropAction.CopyAction | Qt.DropAction.MoveAction | Qt.DropAction.TargetMoveAction,
            default_action,
        )
        self._reset_drag_state()

    def _reset_drag_state(self) -> None:
        self._drag_start_pos = None
        self._drag_start_path = None
        self._clear_drag_selection_artifacts()

    def _clear_drag_selection_artifacts(self) -> None:
        view = cast(QAbstractItemView, self)
        view.setState(QAbstractItemView.State.NoState)
        self._set_drop_target_index(QModelIndex())
        viewport = view.viewport()
        assert viewport is not None
        viewport.update()

    def _drop_target_index_at(self, pos: QPoint) -> QModelIndex:
        index = cast(QAbstractItemView, self).indexAt(pos)
        if not index.isValid():
            return QModelIndex()
        source = index.siblingAtColumn(0)
        try:
            file_info = self._tab._model.fileInfo(source)
        except Exception:
            logger.debug("Could not resolve drop target path", exc_info=True)
            return QModelIndex()
        if not file_info.isDir():
            return QModelIndex()
        return source

    def _set_drop_target_index(self, index: QModelIndex) -> None:
        if self._same_model_index(self._drop_target_index, index):
            return
        previous = self._drop_target_index
        self._drop_target_index = QModelIndex(index) if index.isValid() else QModelIndex()
        self._update_drop_target_rect(previous)
        self._update_drop_target_rect(self._drop_target_index)

    def _update_drop_target_highlight(self, pos: QPoint) -> None:
        self._set_drop_target_index(self._drop_target_index_at(pos))

    def _update_drop_target_rect(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        rect = self._drop_target_rect(index)
        if rect.isValid():
            viewport = cast(QAbstractItemView, self).viewport()
            assert viewport is not None
            viewport.update(rect)

    def _drop_target_rect(self, index: QModelIndex) -> QRect:
        view = cast(QAbstractItemView, self)
        if isinstance(view, QTreeView):
            model = view.model()
            assert model is not None
            root = view.rootIndex()
            column_count = model.columnCount(root)
            rect = view.visualRect(index.siblingAtColumn(0))
            for column in range(1, column_count):
                rect = rect.united(view.visualRect(index.siblingAtColumn(column)))
            return rect
        return view.visualRect(index)

    def _is_drop_target_index(self, index: QModelIndex) -> bool:
        return self._same_model_index(index.siblingAtColumn(0), self._drop_target_index)

    def _clipboard_visual_mode(self, index: QModelIndex) -> _ClipboardVisualMode | None:
        return self._tab._clipboard_visual_mode_for_index(index)

    @staticmethod
    def _same_model_index(left: QModelIndex, right: QModelIndex) -> bool:
        return left == right

    def _drag_paths(self) -> list[Path]:
        selected = self.selected_paths()
        if not self._drag_start_path:
            return selected
        if not selected or self._drag_start_path not in selected:
            return [self._drag_start_path]
        return selected

    def _path_from_index(self, index: QModelIndex) -> Path | None:
        if not index.isValid():
            return None
        source = index.siblingAtColumn(0)
        try:
            path = self._tab._model.filePath(source)
        except Exception:
            logger.debug("Could not resolve drag start path", exc_info=True)
            return None
        if not path:
            return None
        return Path(path)

    def event(self, event: QEvent) -> bool:
        # QAbstractItemView can route internal drags through event() before
        # dragEnterEvent()/dragMoveEvent(), so accept URL drops here as well.
        if event.type() == QEvent.Type.DragEnter:
            return self._handle_drag_enter_event(event)
        if event.type() == QEvent.Type.DragMove:
            return self._handle_drag_move_event(event)
        if event.type() == QEvent.Type.Drop:
            return self._handle_drop_event(event)
        if event.type() == QEvent.Type.DragLeave:
            self._reset_drag_state()
        return super().event(event)  # type: ignore[misc]

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        self._handle_drag_enter_event(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        self._handle_drag_move_event(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self._handle_drop_event(event)

    def _handle_drag_enter_event(self, event) -> bool:
        if event.mimeData().hasUrls():
            action = drop_action_for_modifiers(event.modifiers())
            event.setDropAction(action)
            event.accept()
            return True
        event.ignore()
        return False

    def _handle_drag_move_event(self, event) -> bool:
        if event.mimeData().hasUrls():
            action = drop_action_for_modifiers(event.modifiers())
            view = cast(QAbstractItemView, self)
            if view.state() != QAbstractItemView.State.NoState:
                self._clear_drag_selection_artifacts()
            self._update_drop_target_highlight(event.position().toPoint())
            event.setDropAction(action)
            event.accept()
            return True
        self._set_drop_target_index(QModelIndex())
        event.ignore()
        return False

    def _handle_drop_event(self, event) -> bool:
        if not event.mimeData().hasUrls():
            self._set_drop_target_index(QModelIndex())
            event.ignore()
            return False
        paths = local_paths_from_urls(event.mimeData().urls())
        if not paths:
            self._set_drop_target_index(QModelIndex())
            event.ignore()
            return False
        pos = event.position().toPoint()
        index = cast(QAbstractItemView, self).indexAt(pos)
        target_dir = self._tab._current_path
        if index.isValid():
            file_info = self._tab._model.fileInfo(index)
            target_dir = drop_target_directory(
                self._tab._current_path,
                Path(file_info.absoluteFilePath()),
                item_is_dir=file_info.isDir(),
            )
        move = should_move_from_drop_action(
            event.dropAction(),
            event.modifiers(),
        )
        self._tab._handle_external_drop(paths, target_dir, move)
        self._set_drop_target_index(QModelIndex())
        event.setDropAction(Qt.DropAction.MoveAction if move else Qt.DropAction.CopyAction)
        event.accept()
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        modifiers = event.modifiers()
        navigation_modifiers = modifiers & ~Qt.KeyboardModifier.KeypadModifier
        if navigation_modifiers in (
            Qt.KeyboardModifier.NoModifier,
            Qt.KeyboardModifier.ControlModifier,
        ) and (
            self._select_edge_navigation_target(event.key())
            or self._select_single_navigation_target(event.key())
        ):
            event.accept()
            return
        replacement_event = navigation_event_without_control(event)
        if replacement_event is not None:
            super().keyPressEvent(replacement_event)  # type: ignore[attr-defined]
            event.setAccepted(replacement_event.isAccepted())
            return
        super().keyPressEvent(event)  # type: ignore[attr-defined]

    def _select_edge_navigation_target(self, key: int) -> bool:
        """Home/End を、モデルの先頭行・最終行へ直接移動させる。

        ``QAbstractItemView.moveCursor`` に任せると、タイル表示（``QListView`` の
        ``Batched`` レイアウト）ではレイアウト済みの範囲までしか動かない。
        """
        view = cast(QAbstractItemView, self)
        model = view.model()
        selection_model = view.selectionModel()
        if model is None or selection_model is None:
            return False
        root = view.rootIndex()
        row = navigation_edge_row(key, model.rowCount(root))
        if row is None:
            return False
        target = model.index(row, 0, root)
        if not target.isValid():
            return False
        select_only(view, target)
        view.scrollTo(target)
        return True

    def _select_single_navigation_target(self, key: int) -> bool:
        if isinstance(self, QTreeView) and key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            return False
        action = navigation_cursor_action(key)
        if action is None:
            return False
        view = cast(QAbstractItemView, self)
        selection_model = view.selectionModel()
        if selection_model is None:
            return False
        target = view.moveCursor(action, Qt.KeyboardModifier.NoModifier)
        if not target.isValid():
            return False
        select_only(view, target)
        view.scrollTo(target)
        return True


class _FileTreeView(_BaseFileViewMixin, QTreeView):
    def __init__(self, tab: _FileBrowserViewHost) -> None:
        QTreeView.__init__(self, cast(QWidget, tab))
        self._init_file_view(tab)
        self.setItemDelegate(_DropTargetItemDelegate(self))

        self._rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self.viewport())
        self._rubber_band_origin: QPoint | None = None

        self._last_selection = QItemSelection()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        super().mousePressEvent(event)  # Mixinの処理を先に呼ぶ

        if not self._drag_on_item and event.button() == Qt.MouseButton.LeftButton:
            origin = event.pos()
            self._rubber_band_origin = origin
            self._rubber_band.setGeometry(QRect(origin, QSize()))
            self._rubber_band.show()

            selection_model = self.selectionModel()
            assert selection_model is not None
            self._last_selection = QItemSelection(selection_model.selection())

            event.accept()
            return

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._rubber_band.isVisible() and self._rubber_band_origin is not None:
            rect = QRect(self._rubber_band_origin, event.pos()).normalized()
            self._rubber_band.setGeometry(rect)

            self._update_rubber_band_selection(event.modifiers())

            event.accept()
            return

        super().mouseMoveEvent(event)  # MixinのD&D処理

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._rubber_band.isVisible():
            self._rubber_band.hide()

            self._last_selection = QItemSelection()

            event.accept()
            return

        super().mouseReleaseEvent(event)  # Mixinの処理

    def _visible_row_range(self) -> range:
        """ビューポートに現れている行の範囲を返す。

        ラバーバンド判定は ``viewport_rect`` と交差する行しか選ばないため、
        走査対象を可視範囲へ絞っても選択結果は変わらない。数万件のフォルダで
        マウス移動のたびに全行を走査するとGUIスレッドが固まるため、ここで絞る。
        """
        model = self.model()
        assert model is not None
        row_count = model.rowCount(self.rootIndex())
        viewport = self.viewport()
        assert viewport is not None
        rect = viewport.rect()
        return visible_row_range(
            self.indexAt(rect.topLeft()).row(),
            self.indexAt(rect.bottomLeft()).row(),
            row_count,
        )

    def _update_rubber_band_selection(self, modifiers: Qt.KeyboardModifier) -> None:
        """ラバーバンド内のアイテムをリアルタイムで選択するメソッド"""
        selection_rect = self._rubber_band.geometry()
        root = self.rootIndex()
        model = self.model()
        assert model is not None
        column_count = model.columnCount()
        row_rects: list[tuple[int, QRect]] = []

        for row in self._visible_row_range():
            first_col_index = model.index(row, 0, root)
            if not first_col_index.isValid():
                continue
            last_col_index = model.index(row, column_count - 1, root)
            full_row_rect = self.visualRect(first_col_index).united(self.visualRect(last_col_index))
            row_rects.append((row, full_row_rect))

        viewport = self.viewport()
        assert viewport is not None
        current_rows = rubber_band_intersecting_rows(selection_rect, viewport.rect(), row_rects)
        current_indexes = {(row, column) for row in current_rows for column in range(column_count)}
        previous_indexes = {
            (index.row(), index.column()) for index in self._last_selection.indexes()
        }
        target_rows = rubber_band_target_rows(
            current_indexes,
            previous_indexes,
            control_pressed=bool(modifiers & Qt.KeyboardModifier.ControlModifier),
        )

        target_selection = QItemSelection()
        for row in target_rows:
            start_index = model.index(row, 0, root)
            end_index = model.index(row, column_count - 1, root)
            if start_index.isValid() and end_index.isValid():
                target_selection.select(start_index, end_index)
        selection_model = self.selectionModel()
        assert selection_model is not None
        selection_model.select(target_selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)


class _FileTileView(_BaseFileViewMixin, QListView):
    LAYOUT_BATCH_SIZE = 128

    def __init__(self, tab: _FileBrowserViewHost) -> None:
        QListView.__init__(self, cast(QWidget, tab))
        self._init_file_view(tab)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # SinglePass は挿入バッチごとに全アイテムを一度にレイアウトするため、
        # 大量ファイルのフォルダでGUIスレッドが止まる。Batched なら
        # LAYOUT_BATCH_SIZE 件ずつに割れて、途中でイベントを処理できる。
        self.setLayoutMode(QListView.LayoutMode.Batched)
        self.setBatchSize(self.LAYOUT_BATCH_SIZE)
        self.setSpacing(16)
        self.setUniformItemSizes(True)
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionRectVisible(True)
        self.setItemDelegate(_TwoLineTileNameDelegate(self))
        scroll_bar = self.verticalScrollBar()
        assert scroll_bar is not None
        # Batched レイアウトのやり直しでスクロール位置が飛ぶのを防ぐ。
        self._scroll_keeper = BatchedLayoutScrollKeeper(scroll_bar, self)
        # 画面の回転などで幅が変わったときに、見えていた項目の位置を保つ。
        self._resize_scroll_anchor = ResizeScrollAnchor(self, self)
        self._layout_update_guard = LayoutUpdateGuard(
            self, self.scrollTo, drop_refused=self._reset_drag_state
        )

    def setModel(self, model) -> None:  # noqa: N802
        previous = self.model()
        if previous is not None:
            previous.rowsAboutToBeRemoved.disconnect(self._layout_update_guard.begin)
            previous.layoutAboutToBeChanged.disconnect(self._layout_update_guard.begin)
            previous.rowsAboutToBeInserted.disconnect(self._layout_update_guard.begin)
            previous.rowsRemoved.disconnect(self._remember_scroll_position)
            previous.rowsInserted.disconnect(self._remember_scroll_position)
            previous.layoutChanged.disconnect(self._remember_scroll_position_after_layout)
        self._layout_update_guard.finish(apply_scroll=False)
        if model is not None:
            # ビュー自身の自動スクロールより先に表示を保留する。
            model.rowsAboutToBeRemoved.connect(self._layout_update_guard.begin)
            model.layoutAboutToBeChanged.connect(self._layout_update_guard.begin)
            # 行の追加（貼り付けたフォルダが現れたときなど）も、レイアウトを最初から
            # やり直す。保留しないと、丸められた先頭付近の位置がしばらく描画される。
            model.rowsAboutToBeInserted.connect(self._layout_update_guard.begin)
        super().setModel(model)
        if model is None:
            return
        # ビュー自身の接続より後につなぐ。こうすると、行の増減に伴う
        # 選択の移動（自動スクロール）が済んだあとの位置を覚えられる。
        # バッチレイアウトによる丸めはさらに後で起きるので、間に合う。
        model.rowsRemoved.connect(self._remember_scroll_position)
        model.rowsInserted.connect(self._remember_scroll_position)
        # 並べ替え直し（動的ソートによる行の移動など）も、レイアウトを最初から
        # やり直すので同じく丸められる。コピー中のフォルダは再走査のたびに
        # 更新日時が変わってこれが起き、表示が先頭へ飛んだまま戻らなかった。
        model.layoutChanged.connect(self._remember_scroll_position_after_layout)

    def _remember_scroll_position(self, parent: QModelIndex, first: int, last: int) -> None:
        _ = parent, first, last
        self._remember_scroll_value()

    def _remember_scroll_position_after_layout(self, *_args: object) -> None:
        self._remember_scroll_value()

    def _remember_scroll_value(self) -> None:
        # 幅の変化を追っている間は、丸め途中のスクロール値を覚えても意味がない
        # （列数が変わるので同じ値でも別の場所になる）。項目基準の書き戻しに任せる。
        if self._resize_scroll_anchor.pending:
            return
        self._scroll_keeper.remember()

    def resizeEvent(self, e: QResizeEvent) -> None:  # noqa: N802
        # 幅が変わると列数が変わり、Batched レイアウトが最初からやり直される。
        # やり直しが始まる前（ここ）で、見えている項目を覚えておく。
        if e.oldSize().isValid() and e.size().width() != e.oldSize().width():
            self._scroll_keeper.cancel()
            self._resize_scroll_anchor.remember(e.oldSize())
        super().resizeEvent(e)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        """保留中の画像で描いている間は、ビューポートの中身を動かさない。

        ``QWidget.scroll()`` は画面上の画素を直接ずらし、空いた部分だけを描き直す。
        保留中にバッチレイアウトでスクロール値が丸められると、保留前の画像が
        ずれた位置に残り、空いた部分にだけ画像の端が描かれてしまう。オフセットは
        スクロールバーの値から引かれるので、ここで動かさなくても、保留を解いたときの
        全体再描画で正しい位置に描かれる。
        """
        if self._layout_update_guard.freezing:
            return
        super().scrollContentsBy(dx, dy)

    def ensure_laid_out(self) -> None:
        """未配置の行が残っていれば、全行をその場で配置する。

        Batched では末尾まで配置されるのに数百msかかり、その間は深い位置へ
        スクロールできない。位置を復元するときだけ一括で配置する
        （固定グリッドなので 5,900 件で約30ms）。
        """
        model = self.model()
        count = model.rowCount(self.rootIndex()) if model is not None else 0
        if model is None or not count:
            return
        if not self.visualRect(model.index(count - 1, 0, self.rootIndex())).isEmpty():
            return
        self.layout_all()

    def layout_all(self) -> None:
        """全行をその場で配置し、スクロールバーの有無も含めて幅を確定させる。

        バーの表示は配置のあとイベントループを回って初めて変わり、幅が変わると
        列数も変わって位置がずれる。先に出した状態で配置し、不要だったときだけ
        やり直す。
        """
        viewport = self.viewport()
        assert viewport is not None
        policy = self.verticalScrollBarPolicy()
        self.setLayoutMode(QListView.LayoutMode.SinglePass)
        try:
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            width = viewport.width()
            self.doItemsLayout()  # pyright: ignore[reportAttributeAccessIssue]
            self.setVerticalScrollBarPolicy(policy)
            if viewport.width() != width:
                self.doItemsLayout()  # pyright: ignore[reportAttributeAccessIssue]
        finally:
            self.setLayoutMode(QListView.LayoutMode.Batched)

    def setRootIndex(self, index: QModelIndex) -> None:  # noqa: N802
        # 別のディレクトリを表示するときは、前の位置を持ち越さない。
        self._layout_update_guard.finish(apply_scroll=False)
        self._scroll_keeper.cancel()
        self._resize_scroll_anchor.cancel()
        super().setRootIndex(index)

    def scrollTo(  # noqa: N802
        self,
        index: QModelIndex,
        hint: QAbstractItemView.ScrollHint = QAbstractItemView.ScrollHint.EnsureVisible,
    ) -> None:
        # 明示的なスクロール（選択の復元など）が入ったら、そちらを優先する。
        self._scroll_keeper.cancel()
        self._resize_scroll_anchor.cancel()
        if self._layout_update_guard.defer_scroll(index, hint):
            return
        super().scrollTo(index, hint)
