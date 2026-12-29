from __future__ import annotations

from pathlib import Path
from threading import Event
from typing import cast

import pytest
from PyQt6.QtCore import (
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QSize,
    Qt,
    QThreadPool,
    QUrl,
)
from PyQt6.QtGui import (
    QDragEnterEvent,
    QIcon,
    QKeyEvent,
    QPainter,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QStandardItem,
    QStandardItemModel,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QListView,
    QMessageBox,
    QStyle,
    QStyleOptionViewItem,
)

import omnidesk.ui.file_browser.delegates as file_browser_delegates_module
import omnidesk.ui.file_browser.navigation_controller as file_browser_navigation_controller_module
import omnidesk.ui.file_browser.status_controller as file_browser_status_controller_module
from omnidesk.ui import job_priority
from omnidesk.ui.file_browser_status import BrowserStatus
from omnidesk.ui.file_browser_tab import (
    FileBrowserTab,
    navigation_cursor_action,
    navigation_edge_row,
    navigation_event_without_control,
)
from omnidesk.ui.file_operation_jobs import FileOperationJob
from omnidesk.ui.file_operations import FileOperationRequest, FileOperationResult


def _quiesce(qtbot, tab: FileBrowserTab) -> None:
    """タブが生きているうちに、バックグラウンド処理を止めて完了通知を捌く。

    実ジョブを走らせたままテストを終えると、完了通知が次のテストの最中に届く。
    そのころには pytest-qt の例外捕捉が外れているため、スロット内で例外が起きると
    PyQt6 が ``qFatal()`` を呼び、トレースバックもテストサマリも出ないまま
    プロセスごと落ちる（CIで実際に発生した）。
    """
    tab.cancel_all_work_for_shutdown()
    pool = QThreadPool.globalInstance()
    assert pool is not None
    pool.clear()
    assert pool.waitForDone(10000)
    qtbot.wait(50)  # 積み残したキュー配送を捌く


class _MouseMoveStub:
    def __init__(self, position: QPointF) -> None:
        self._position = position
        self.accepted = False

    def buttons(self) -> Qt.MouseButton:
        return Qt.MouseButton.LeftButton

    def position(self) -> QPointF:
        return self._position

    def accept(self) -> None:
        self.accepted = True


class _MouseReleaseStub:
    def __init__(self, button: Qt.MouseButton) -> None:
        self._button = button
        self.accepted = False

    def button(self) -> Qt.MouseButton:
        return self._button

    def accept(self) -> None:
        self.accepted = True


class _DropStub:
    def __init__(
        self,
        mime_data: QMimeData,
        *,
        drop_action: Qt.DropAction = Qt.DropAction.MoveAction,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> None:
        self._mime_data = mime_data
        self._drop_action = drop_action
        self._modifiers = modifiers
        self.accepted = False
        self.ignored = False

    def mimeData(self) -> QMimeData:  # noqa: N802
        return self._mime_data

    def position(self) -> QPointF:
        return QPointF(1, 1)

    def dropAction(self) -> Qt.DropAction:  # noqa: N802
        return self._drop_action

    def modifiers(self) -> Qt.KeyboardModifier:
        return self._modifiers

    def setDropAction(self, action: Qt.DropAction) -> None:  # noqa: N802
        self._drop_action = action

    def accept(self) -> None:
        self.accepted = True

    def ignore(self) -> None:
        self.ignored = True


def test_file_browser_tab_initializes_and_navigates(qtbot, tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("sample", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    with qtbot.waitSignal(tab.directoryChanged, timeout=1000) as blocker:
        tab.navigate_to(tmp_path)

    assert tab.current_path() == tmp_path
    assert tab._path_edit.text() == str(tmp_path)
    assert blocker.args == [tmp_path]
    assert tab.name_column_width() == FileBrowserTab.DEFAULT_NAME_COLUMN_WIDTH
    assert tab._navigation_history == []
    assert not tab._back_button.isEnabled()


def test_file_browser_tab_navigate_to_file_uses_parent(qtbot, tmp_path: Path) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_text("file", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    tab.navigate_to(file_path)

    assert tab.current_path() == tmp_path


def test_file_browser_tab_warns_for_missing_navigation(monkeypatch, qtbot, tmp_path: Path) -> None:
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.navigation_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    missing = tmp_path / "missing"
    tab.navigate_to(missing)

    assert warnings == [("Cannot navigate", f"{missing} does not exist.")]
    assert not tab._has_loaded_root


def test_file_browser_tab_go_up_selects_previous_folder(monkeypatch, qtbot, tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    selected: list[tuple[Path, QAbstractItemView.ScrollHint]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(child)
    monkeypatch.setattr(
        tab,
        "_select_path",
        lambda path, scroll_hint=QAbstractItemView.ScrollHint.EnsureVisible: (
            selected.append((path, scroll_hint)) or True
        ),
    )

    tab.go_up()
    qtbot.wait(20)

    assert tab.current_path() == parent
    assert selected == [(child, QAbstractItemView.ScrollHint.PositionAtCenter)]


def test_file_browser_tab_go_up_invalidates_folder_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(child)
    monkeypatch.setattr(
        tab._model,
        "invalidate_folder_thumbnail_preview",
        invalidated.append,
    )
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: path == child and previous is not None,
    )

    tab.go_up()

    assert invalidated == [child]


def test_file_browser_tab_go_up_keeps_folder_preview_when_directory_unchanged(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(child)
    monkeypatch.setattr(
        tab._model,
        "invalidate_folder_thumbnail_preview",
        invalidated.append,
    )
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: False,
    )

    tab.go_up()

    assert invalidated == []


def test_file_browser_tab_navigation_buttons_use_modern_arrow_text(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    for button, name, text in (
        (tab._back_button, "Back", "←"),
        (tab._forward_button, "Forward", "→"),
        (tab._up_button, "Up", "↑"),
    ):
        assert button.text() == text
        assert button.accessibleName() == name
        assert button.icon().isNull()
        assert button.toolTip()


def test_file_browser_tab_backspace_shortcut_goes_back(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    shortcuts = {
        shortcut.key().toString() for shortcut in cast(list[QShortcut], tab.findChildren(QShortcut))
    }

    assert "Backspace" in shortcuts


def test_file_browser_tab_go_back_and_forward_navigate_history(qtbot, tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    third = tmp_path / "third"
    first.mkdir()
    second.mkdir()
    third.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    tab.navigate_to(first)
    tab.navigate_to(second)
    tab.navigate_to(third)

    assert tab._navigation_history[-2:] == [first, second]
    assert not tab._forward_history
    assert tab._back_button.isEnabled()
    assert not tab._forward_button.isEnabled()

    tab.go_back()

    assert tab.current_path() == second
    assert tab._navigation_history[-1] == first
    assert tab._forward_history == [third]
    assert tab._back_button.isEnabled()
    assert tab._forward_button.isEnabled()

    tab.go_forward()

    assert tab.current_path() == third
    assert tab._navigation_history[-2:] == [first, second]
    assert not tab._forward_history


def test_file_browser_tab_go_back_selects_folder_left_behind(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    selected: list[tuple[Path, QAbstractItemView.ScrollHint]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(parent)
    tab.navigate_to(child)
    monkeypatch.setattr(
        tab,
        "_select_path",
        lambda path, scroll_hint=QAbstractItemView.ScrollHint.EnsureVisible: (
            selected.append((path, scroll_hint)) or True
        ),
    )

    tab.go_back()

    assert tab.current_path() == parent
    qtbot.waitUntil(lambda: bool(selected), timeout=1000)
    assert selected == [(child, QAbstractItemView.ScrollHint.PositionAtCenter)]


def test_file_browser_tab_go_back_to_parent_invalidates_folder_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(parent)
    tab.navigate_to(child)
    monkeypatch.setattr(
        tab._model,
        "invalidate_folder_thumbnail_preview",
        invalidated.append,
    )
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: path == child and previous is not None,
    )

    tab.go_back()

    assert invalidated == [child]


def test_file_browser_tab_go_back_to_non_parent_keeps_unchanged_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    for path in (first, second):
        path.mkdir()
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(first)
    tab.navigate_to(second)
    monkeypatch.setattr(
        tab._model,
        "invalidate_folder_thumbnail_preview",
        invalidated.append,
    )

    tab.go_back()

    assert invalidated == []


def test_file_browser_tab_leaving_changed_directory_invalidates_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "folder"
    child = folder / "child"
    folder.mkdir()
    child.mkdir()
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(folder)
    tab._mark_current_directory_changed()
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: False,
    )

    tab.navigate_to(child)

    assert invalidated == [folder]
    assert not tab._current_directory_has_local_changes


def test_file_browser_tab_leaving_changed_directory_for_sibling_invalidates_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(first)
    tab._mark_current_directory_changed()
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: False,
    )

    tab.navigate_to(second)

    assert invalidated == [first]


def test_file_browser_tab_navigate_to_same_path_keeps_local_change_flag(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    tab._mark_current_directory_changed()
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)

    tab.navigate_to(tmp_path)

    assert tab._current_directory_has_local_changes
    assert invalidated == []


def test_file_browser_tab_failed_history_navigation_keeps_stacks(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(first)
    tab.navigate_to(second)
    first.rmdir()
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.navigation_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab.go_back()

    assert warnings == [("Cannot navigate", f"{first} does not exist.")]
    assert tab.current_path() == second
    assert tab._navigation_history == [first]
    assert tab._forward_history == []
    assert tab._back_button.isEnabled()
    assert not tab._forward_button.isEnabled()


def test_file_browser_tab_go_up_does_not_record_navigation_history(qtbot, tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    sibling = tmp_path / "sibling"
    child.mkdir(parents=True)
    sibling.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(sibling)
    tab.navigate_to(child)
    history_before = list(tab._navigation_history)

    tab.go_up()

    assert tab.current_path() == parent
    assert tab._navigation_history == history_before


def test_file_browser_tab_refresh_preserves_selection_and_resorts(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    selected_path = tmp_path / "selected"
    selected_path.mkdir()
    navigated: list[Path] = []
    sorted_columns: list[tuple[int, Qt.SortOrder]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_selected_index_path", lambda: selected_path)
    rescans: list[bool] = []
    monkeypatch.setattr(tab._model, "rescan", lambda: rescans.append(True))
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: None)
    monkeypatch.setattr(
        tab._model,
        "sort",
        lambda column, order: sorted_columns.append((column, order)),
    )

    tab.refresh(force=True)

    qtbot.waitUntil(lambda: bool(sorted_columns), timeout=1000)
    # 明示的な再読込は走査のやり直し。モデルは作り直さない。
    assert rescans == [True]
    assert navigated == []
    assert tab._refresh_selection_path == selected_path
    assert tab._pending_selection_scroll_hint == QAbstractItemView.ScrollHint.EnsureVisible
    assert sorted_columns == [(0, Qt.SortOrder.AscendingOrder)]


def test_file_browser_tab_refresh_without_force_does_not_rebuild_model(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """ファイル操作後の refresh でモデルを作り直さないこと。

    以前は削除1件ごとに「親へ setRootPath → 自分へ戻す」でディレクトリを丸ごと
    読み直しており、7,500件のフォルダでは全行の削除→再挿入と再レイアウトが走って
    数秒のGUI停止になっていた。行の増減は QFileSystemWatcher が追従するので、
    通常経路で作り直す必要はない。
    """
    selected_path = tmp_path / "keep.txt"
    selected_path.write_text("keep", encoding="utf-8")
    navigated: list[Path] = []
    reset_roots: list[Path] = []
    sorted_columns: list[tuple[int, Qt.SortOrder]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_selected_index_path", lambda: selected_path)
    monkeypatch.setattr(tab, "navigate_to", lambda path: navigated.append(path) or True)
    monkeypatch.setattr(tab._model, "rescan", lambda: reset_roots.append(tab._current_path))
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: None)
    monkeypatch.setattr(
        tab._model,
        "sort",
        lambda column, order: sorted_columns.append((column, order)),
    )

    tab.refresh()

    assert navigated == []
    assert reset_roots == []
    assert tab._deferred_refresh_target is None
    # 並べ替えは1回だけ。選択の復元対象は従来どおり保持する。
    assert sorted_columns == [(0, Qt.SortOrder.AscendingOrder)]
    assert tab._refresh_selection_path == selected_path


def test_file_browser_tab_refresh_retries_failed_thumbnails(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "navigate_to", lambda path: True)
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: None)
    monkeypatch.setattr(tab._model, "sort", lambda column, order: None)
    tab._source_model._failed.add(str(tmp_path / "locked.png"))

    tab.refresh()

    assert tab._source_model._failed == set()


def test_file_browser_tab_refresh_keeps_explicit_pending_selection(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    old_selection = tmp_path / "old.txt"
    pending_selection = tmp_path / "created.txt"
    old_selection.write_text("old", encoding="utf-8")
    pending_selection.write_text("created", encoding="utf-8")
    navigated: list[Path] = []
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    # 実際に開いておく。開いていないと走査が走らず、完了通知も来ない。
    tab.navigate_to(tmp_path)
    qtbot.waitUntil(lambda: tab._model.rowCount() == 2, timeout=5000)
    tab._pending_selection_path = pending_selection
    monkeypatch.setattr(tab, "_selected_index_path", lambda: old_selection)
    monkeypatch.setattr(tab, "navigate_to", lambda path: navigated.append(path) or True)
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: None)
    monkeypatch.setattr(
        tab, "_select_path", lambda path, *args, **kwargs: selected.append(path) or False
    )

    tab.refresh(force=True)

    # 走査結果が届いてから仕上げる。
    qtbot.waitUntil(lambda: bool(selected), timeout=5000)
    assert tab._pending_selection_path == pending_selection
    assert tab._refresh_selection_path == pending_selection
    # 仕上げ（_complete_refresh）と走査完了通知の両方から復元を試みる。
    # どちらも同じ保留パスが対象で、他のパスを選びにいくことはない。
    assert set(selected) == {pending_selection}


def test_file_browser_tab_refresh_and_select_keeps_pending_until_model_ready(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """作成直後でモデルにまだ行が無くても、選択対象を取り下げないこと。

    ``_refresh_and_select`` はモデルを作り直さなくなった（``force`` なし）ので、
    行が現れるまでの待ちは ``SortRefreshController`` の選択復元リトライが担う。
    """
    target = tmp_path / "created.txt"
    target.write_text("created", encoding="utf-8")
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    tab._has_loaded_root = True
    monkeypatch.setattr(
        tab,
        "_select_path",
        lambda path, scroll_hint=QAbstractItemView.ScrollHint.EnsureVisible, **kwargs: (
            selected.append(path) or False
        ),
    )

    tab._refresh_and_select(target)

    # refresh 内（_complete_refresh）と refresh_and_select の両方から復元を試みる。
    # 行がまだ無い間はどちらも index が無効で即 False を返すだけの空振り。
    assert selected == [target, target]
    assert tab._pending_selection_path == target
    assert tab._refresh_selection_path == target
    # モデルの作り直しは走らない。
    assert tab._deferred_refresh_target is None


def test_file_browser_tab_pending_selection_survives_deferred_refresh(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    target = tmp_path / "created.txt"
    target.write_text("created", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._pending_selection_path = target
    tab._deferred_refresh_target = tmp_path
    monkeypatch.setattr(tab, "_select_path", lambda path, *args, **kwargs: True)

    assert tab._select_pending_path_if_ready()
    assert tab._pending_selection_path == target


def test_file_browser_tab_deferred_refresh_clears_pending_selection_after_ready(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    target = tmp_path / "created.txt"
    target.write_text("created", encoding="utf-8")
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    tab._has_loaded_root = True
    tab._pending_selection_path = target
    tab._deferred_refresh_target = tmp_path
    monkeypatch.setattr(tab, "navigate_to", lambda path: True)
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: None)
    monkeypatch.setattr(
        tab,
        "_select_path",
        lambda path, *args, **kwargs: selected.append(path) or True,
    )

    tab._complete_deferred_refresh()

    assert selected == [target]
    assert tab._pending_selection_path is None
    assert tab._pending_selection_scroll_hint == QAbstractItemView.ScrollHint.EnsureVisible


def _visible_names(tab: FileBrowserTab) -> list[str]:
    """タブに見えているエントリ名を返す。"""
    model = tab._model
    return [
        model.index(row, 0).data(Qt.ItemDataRole.DisplayRole) for row in range(model.rowCount())
    ]


def test_file_browser_tab_refresh_keeps_the_model_on_the_current_directory(
    qtbot,
    tmp_path: Path,
) -> None:
    """refresh 後もモデルが同じディレクトリを見ていること。

    フラットなモデルなので、ビューのルートインデックスは常に不正値。
    どのディレクトリを見ているかは rootPath() が持つ。
    """
    current = tmp_path / "current"
    current.mkdir()
    (current / "a.txt").write_text("a", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(current)

    tab.refresh()

    qtbot.waitUntil(lambda: "a.txt" in _visible_names(tab), timeout=3000)
    assert Path(tab._model.rootPath()) == current
    assert tab.current_path() == current
    assert not tab._tree_view.rootIndex().isValid()
    assert not tab._tile_view.rootIndex().isValid()


def test_file_browser_tab_shutdown_cancels_deferred_refresh(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    monkeypatch.setattr(tab._model, "rescan", lambda: None)

    tab.refresh(force=True)

    assert tab._deferred_refresh_timer.isActive()
    assert tab._deferred_refresh_target == tmp_path

    tab.cancel_all_work_for_shutdown()

    assert not tab._deferred_refresh_timer.isActive()
    assert tab._deferred_refresh_target is None


def test_file_browser_tab_refresh_sort_does_not_override_new_user_selection(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    old_selection = tmp_path / "old.txt"
    new_selection = tmp_path / "new.txt"
    old_selection.write_text("old", encoding="utf-8")
    new_selection.write_text("new", encoding="utf-8")
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    tab._refresh_sort_active = True
    tab._refresh_sort_retries = 3
    tab._refresh_selection_path = old_selection
    monkeypatch.setattr(tab, "_selected_index_path", lambda: new_selection)
    monkeypatch.setattr(
        tab, "_select_path", lambda path, *args, **kwargs: selected.append(path) or True
    )

    tab._apply_refresh_sort()

    assert selected == []
    assert tab._refresh_selection_path is None
    assert not tab._refresh_sort_active
    assert tab._refresh_sort_retries == 0


def test_file_browser_tab_settled_scroll_does_not_override_new_user_selection(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    old_selection = tmp_path / "old"
    new_selection = tmp_path / "new"
    old_selection.mkdir()
    new_selection.mkdir()
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._settled_scroll_path = old_selection
    tab._settled_scroll_retries = 3
    monkeypatch.setattr(tab, "_selected_index_path", lambda: new_selection)
    monkeypatch.setattr(
        tab,
        "_select_path",
        lambda path, scroll_hint=QAbstractItemView.ScrollHint.EnsureVisible, **kwargs: (
            selected.append(path) or True
        ),
    )

    tab._apply_settled_scroll()

    assert selected == []
    assert tab._settled_scroll_path is None
    assert tab._settled_scroll_retries == 0


def test_file_browser_tab_new_navigation_clears_forward_history(qtbot, tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    third = tmp_path / "third"
    fourth = tmp_path / "fourth"
    for path in (first, second, third, fourth):
        path.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(first)
    tab.navigate_to(second)
    tab.navigate_to(third)
    tab.go_back()

    tab.navigate_to(fourth)

    assert tab.current_path() == fourth
    assert not tab._forward_history
    assert not tab._forward_button.isEnabled()


def test_file_browser_tab_name_column_width_and_view_toggle(qtbot) -> None:
    tab = FileBrowserTab(name_column_width=222)
    qtbot.addWidget(tab)

    assert tab.name_column_width() == 222

    tab.set_name_column_width(333)
    assert tab.name_column_width() == 333

    before = tab._media_icon_mode
    tab._handle_view_toggle_clicked()

    assert tab._media_icon_mode is (not before)
    assert tab._toggle_view_button.text() in {"List View", "Tile View"}


def test_manual_list_view_persists_through_media_mode_update(qtbot, tmp_path: Path) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)

    # 既定はタイル表示。手動でリスト表示へ切り替える。
    assert tab._media_icon_mode is True
    tab._handle_view_toggle_clicked()
    assert tab._media_icon_mode is False

    # 削除後の refresh などで呼ばれる経路でも、手動選択を維持する。
    tab._update_media_mode(tmp_path, select_default=False)
    assert tab._media_icon_mode is False


def test_file_browser_tab_tile_view_uses_batched_fixed_grid(qtbot) -> None:
    """タイルのレイアウトをバッチ分割すること。

    SinglePass だと挿入バッチごとに全アイテムを一度に並べ直すため、大量ファイルの
    フォルダでGUIスレッドが止まる。グリッドが固定（Static + uniformItemSizes）で
    ある点は従来どおり。
    """
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    tile_view = tab._tile_view

    assert tile_view.movement() == QListView.Movement.Static
    assert tile_view.layoutMode() == QListView.LayoutMode.Batched
    assert tile_view.batchSize() == tab._tile_view.LAYOUT_BATCH_SIZE
    assert tile_view.uniformItemSizes()
    assert tile_view.wordWrap()
    assert tile_view.textElideMode() == Qt.TextElideMode.ElideNone


def test_file_browser_tab_tile_view_wraps_long_names_by_character(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    name = "(C56) [ART THEATER] M.F.H.H. M&D (宇宙海賊ミトの大冒険、おジャ魔女どれみ)"

    wrapped = delegate._two_line_text(name, tab._tile_view.fontMetrics(), 120)
    lines = wrapped.splitlines()

    assert len(lines) == 2
    assert lines[0] != name
    assert all(line for line in lines)


def test_file_browser_tab_tile_delegate_places_two_line_label_below_icon(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 184, 222)
    option.decorationSize = QSize(160, 160)
    option.fontMetrics = tab._tile_view.fontMetrics()

    icon_rect, text_rect = delegate._tile_rects(option)

    assert icon_rect == QRect(12, 4, 160, 160)
    assert text_rect.y() > icon_rect.bottom()
    assert text_rect.height() == option.fontMetrics.lineSpacing() * 2
    assert text_rect.bottom() <= option.rect.bottom()


def test_file_browser_tab_tile_delegate_keeps_generated_thumbnail_height(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    thumbnail = QPixmap(160, 160)
    thumbnail.fill()
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 166, 110)
    option.decorationSize = QSize(160, 160)
    option.icon = QIcon(thumbnail)
    option.fontMetrics = tab._tile_view.fontMetrics()

    icon_size = delegate._stable_thumbnail_icon_size(option, QIcon.Mode.Normal)
    icon_rect, text_rect = delegate._tile_rects(option, icon_size=icon_size)

    assert icon_size == QSize(160, 160)
    assert icon_rect == QRect(3, 4, 160, 160)
    assert text_rect.y() > icon_rect.bottom()


def test_file_browser_tab_tile_delegate_keeps_generated_thumbnail_height_when_selected(
    qtbot,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    thumbnail = QPixmap(160, 160)
    thumbnail.fill()
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 166, 110)
    option.decorationSize = QSize(160, 160)
    option.icon = QIcon(thumbnail)
    option.fontMetrics = tab._tile_view.fontMetrics()

    icon_size = delegate._stable_thumbnail_icon_size(option, QIcon.Mode.Selected)

    assert icon_size == QSize(160, 160)


def test_file_browser_tab_tile_delegate_keeps_default_folder_icon_clipped(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 166, 110)
    option.decorationSize = QSize(160, 160)
    option.icon = tab.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
    option.fontMetrics = tab._tile_view.fontMetrics()

    icon_size = delegate._stable_thumbnail_icon_size(option, QIcon.Mode.Normal)
    icon_rect, _ = delegate._tile_rects(option, icon_size=icon_size)

    assert icon_size is None
    assert icon_rect.height() == 110


def test_file_browser_tab_tile_delegate_does_not_fill_selected_tile_background(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 20, 20)
    option.palette = tab._tile_view.palette()
    option.state = QStyle.StateFlag.State_Selected
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)

    delegate._draw_tile_background(painter, option, tab._tile_view.style())
    painter.end()

    assert pixmap.toImage().pixelColor(0, 0) != option.palette.highlight().color()
    assert pixmap.toImage().pixelColor(19, 19) != option.palette.highlight().color()


def test_file_browser_tab_tile_delegate_clears_stale_label_highlight(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow(QStandardItem("AdwCleaner[C00].txt"))
    index = model.index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 184, 222)
    option.decorationSize = QSize(160, 160)
    option.fontMetrics = tab._tile_view.fontMetrics()
    option.palette = tab._tile_view.palette()
    option.widget = tab._tile_view
    _, text_rect = delegate._tile_rects(option)
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(option.palette.base().color())

    selected_option = QStyleOptionViewItem(option)
    selected_option.state = QStyle.StateFlag.State_Selected
    painter = QPainter(pixmap)
    delegate.paint(painter, selected_option, index)
    painter.end()

    unselected_option = QStyleOptionViewItem(option)
    unselected_option.state = QStyle.StateFlag.State_None
    painter = QPainter(pixmap)
    delegate.paint(painter, unselected_option, index)
    painter.end()

    image = pixmap.toImage()
    highlight = option.palette.highlight().color()
    for x in range(text_rect.left(), text_rect.right() + 1):
        assert image.pixelColor(x, text_rect.top()) != highlight
        assert image.pixelColor(x, text_rect.bottom()) != highlight


def test_file_browser_tab_tile_delegate_clips_icon_to_icon_rect(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    pixmap = QPixmap(80, 80)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    icon_rect = QRect(20, 20, 20, 20)

    class OversizedIcon:
        def paint(self, painter, rect, alignment, mode, state) -> None:
            painter.fillRect(rect.adjusted(-10, -10, 10, 10), Qt.GlobalColor.red)

    delegate._draw_icon(
        painter,
        cast(QIcon, OversizedIcon()),
        icon_rect,
        QIcon.Mode.Normal,
    )
    painter.end()

    image = pixmap.toImage()
    assert image.pixelColor(icon_rect.center()) == Qt.GlobalColor.red
    assert image.pixelColor(icon_rect.left() - 1, icon_rect.center().y()).alpha() == 0
    assert image.pixelColor(icon_rect.right() + 1, icon_rect.center().y()).alpha() == 0
    assert image.pixelColor(icon_rect.center().x(), icon_rect.top() - 1).alpha() == 0
    assert image.pixelColor(icon_rect.center().x(), icon_rect.bottom() + 1).alpha() == 0


def test_file_browser_tab_tile_delegate_marks_copy_clipboard_target(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow(QStandardItem("copy-target.txt"))
    index = model.index(0, 0)
    tab._tile_view.setModel(model)
    monkeypatch.setattr(tab, "_clipboard_visual_mode_for_index", lambda _index: "copy")
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 184, 222)
    option.decorationSize = QSize(160, 160)
    option.fontMetrics = tab._tile_view.fontMetrics()
    option.palette = tab._tile_view.palette()
    option.widget = tab._tile_view
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(option.palette.base().color())
    painter = QPainter(pixmap)

    delegate.paint(painter, option, index)
    painter.end()

    image = pixmap.toImage()
    assert image.pixelColor(1, 1) != option.palette.base().color()
    assert image.pixelColor(1, 1) != option.palette.highlight().color()


def test_file_browser_tab_tree_delegate_marks_copy_clipboard_target(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._DropTargetItemDelegate, tab._tree_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow(QStandardItem("copy-target.txt"))
    index = model.index(0, 0)
    tab._tree_view.setModel(model)
    monkeypatch.setattr(tab, "_clipboard_visual_mode_for_index", lambda _index: "copy")
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 120, 20)
    option.palette = tab._tree_view.palette()
    option.widget = tab._tree_view
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(option.palette.base().color())
    painter = QPainter(pixmap)

    delegate.paint(painter, option, index)
    painter.end()

    assert pixmap.toImage().pixelColor(0, 10) != option.palette.base().color()


def test_file_browser_tab_tree_delegate_marks_copy_only_on_first_column(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._DropTargetItemDelegate, tab._tree_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow([QStandardItem("copy-target.txt"), QStandardItem("detail")])
    index = model.index(0, 1)
    tab._tree_view.setModel(model)
    monkeypatch.setattr(tab, "_clipboard_visual_mode_for_index", lambda _index: "copy")
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 120, 20)
    option.palette = tab._tree_view.palette()
    option.widget = tab._tree_view
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(option.palette.base().color())
    painter = QPainter(pixmap)

    delegate.paint(painter, option, index)
    painter.end()

    assert pixmap.toImage().pixelColor(0, 10) == option.palette.base().color()


def test_file_browser_tab_address_bar_opens_existing_file(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_text("file", encoding="utf-8")
    opened: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_open_file", lambda path: opened.append(path))

    tab._path_edit.setText("file.txt")
    tab._handle_path_entered()

    assert opened == [file_path]


def test_file_browser_tab_address_bar_runs_unknown_command(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    commands: list[str] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(
        tab._address_bar_controller,
        "execute_command",
        lambda command: commands.append(command),
    )

    tab._path_edit.setText("not-a-path --flag")
    tab._handle_path_entered()

    assert commands == ["not-a-path --flag"]


def test_file_browser_tab_delete_cancel_does_not_refresh(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_text("file", encoding="utf-8")
    refreshed: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [file_path])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: None)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args, **kwargs: QMessageBox.StandardButton.No,
    )

    tab._delete_selected()

    assert refreshed == []
    assert file_path.exists()


def test_file_browser_tab_execute_command_handles_parse_error(monkeypatch, qtbot) -> None:
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._execute_address_command('"unterminated')

    assert warnings
    assert warnings[0][0] == "Command"


def test_file_browser_tab_execute_command_warns_when_missing(monkeypatch, qtbot) -> None:
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        tab._address_bar_controller, "resolve_program", lambda program: (None, False)
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._execute_address_command("missing-tool --flag")

    assert warnings == [
        ("Command not found", "'missing-tool' is not found in current folder or PATH.")
    ]


def test_file_browser_tab_execute_command_starts_direct_and_batch(monkeypatch, qtbot) -> None:
    starts: list[tuple[str, list[str], str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QProcess.startDetached",
        lambda program, args, cwd: starts.append((program, list(args), cwd)) or (True, 1234),
    )

    monkeypatch.setattr(
        tab._address_bar_controller,
        "resolve_program",
        lambda program: ("C:/bin/tool.exe", False),
    )
    tab._execute_address_command("tool --flag")

    monkeypatch.setattr(
        tab._address_bar_controller,
        "resolve_program",
        lambda program: ("C:/bin/script.cmd", True),
    )
    monkeypatch.setenv("COMSPEC", "C:/Windows/System32/cmd.exe")
    tab._execute_address_command("script arg")

    assert starts[0] == ("C:/bin/tool.exe", ["--flag"], str(tab.current_path()))
    assert starts[1] == (
        "C:/Windows/System32/cmd.exe",
        ["/C", "C:/bin/script.cmd", "arg"],
        str(tab.current_path()),
    )


def test_file_browser_tab_execute_command_strips_argument_quotes(monkeypatch, qtbot) -> None:
    starts: list[tuple[str, list[str], str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QProcess.startDetached",
        lambda program, args, cwd: starts.append((program, list(args), cwd)) or (True, 1234),
    )
    monkeypatch.setattr(
        tab._address_bar_controller,
        "resolve_program",
        lambda program: ("C:/bin/tool.exe", False),
    )

    tab._execute_address_command('tool "a b.txt" plain.txt')

    assert starts == [("C:/bin/tool.exe", ["a b.txt", "plain.txt"], str(tab.current_path()))]


def test_file_browser_tab_execute_command_starts_cmd_special_case(monkeypatch, qtbot) -> None:
    starts: list[tuple[str, list[str], str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setenv("COMSPEC", "C:/Windows/System32/cmd.exe")
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QProcess.startDetached",
        lambda program, args, cwd: starts.append((program, list(args), cwd)) or (True, 1234),
    )

    tab._execute_address_command("cmd")

    assert starts == [("C:/Windows/System32/cmd.exe", [], str(tab.current_path()))]


def test_file_browser_tab_activate_deactivate_thumbnail_state(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    tab.activate()
    assert tab._is_active
    assert tab._thumbnail_request_timer.isActive()

    tab.deactivate()
    assert not tab._is_active
    assert not tab._thumbnail_request_timer.isActive()
    assert not tab._thumbnail_scroll_settle_timer.isActive()
    assert not tab._thumbnail_idle_batch_timer.isActive()


def test_file_browser_tab_resize_event_restarts_thumbnails_when_active(
    monkeypatch,
    qtbot,
) -> None:
    restarted: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._is_active = True
    monkeypatch.setattr(tab, "_restart_thumbnail_requests", lambda: restarted.append(True))

    tab.resizeEvent(QResizeEvent(QSize(640, 480), QSize(320, 240)))

    assert restarted == [True]


def test_file_browser_tab_row_changes_restart_visible_thumbnail_requests(
    monkeypatch,
    qtbot,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    settled: list[bool] = []
    sorted_: list[bool] = []
    restarted: list[bool] = []
    monkeypatch.setattr(tab, "_schedule_settled_scroll", lambda: settled.append(True))
    monkeypatch.setattr(tab, "_schedule_refresh_sort", lambda: sorted_.append(True))
    monkeypatch.setattr(tab, "_restart_thumbnail_requests", lambda: restarted.append(True))

    tab._on_rows_inserted(QModelIndex(), 3, 7)
    tab._on_rows_removed(QModelIndex(), 3, 7)

    assert settled == [True, True]
    assert sorted_ == [True, True]
    assert restarted == [True, True]


def test_file_browser_tab_deactivate_does_not_cancel_file_operation_jobs(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    job = FileOperationJob(FileOperationRequest([], None, "delete"), tab._file_operation_signals, 1)
    tab._file_operation_jobs.append(job)

    tab.activate()
    tab.deactivate()

    assert not job.cancelled


def test_file_browser_tab_shutdown_cancels_file_operation_jobs(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    job = FileOperationJob(FileOperationRequest([], None, "delete"), tab._file_operation_signals, 1)
    tab._file_operation_jobs.append(job)

    tab.cancel_all_work_for_shutdown()

    assert job.cancelled
    assert tab._file_operation_jobs == []


def test_file_browser_tab_shutdown_waits_for_model_background_work(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    shutdown: list[bool] = []
    monkeypatch.setattr(tab._model, "shutdown_background_work", lambda: shutdown.append(True))

    tab.cancel_all_work_for_shutdown()

    assert shutdown == [True]


def test_file_browser_tab_cancelled_file_operation_result_does_not_update_ui(
    monkeypatch,
    qtbot,
) -> None:
    warnings: list[tuple[str, str]] = []
    refreshed: list[bool] = []
    changed_dirs: list[list[Path]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(tab, "_mark_changed_directories", lambda dirs: changed_dirs.append(dirs))
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._handle_file_operation_finished(
        FileOperationResult(["cancelled"], [Path("dest")], cancelled=True)
    )

    assert warnings == []
    assert refreshed == []
    assert changed_dirs == []


def test_file_browser_tab_restore_selection_after_removed_paths_refreshes_current_dir(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    removed = tmp_path / "removed.txt"
    replacement = tmp_path / "next.txt"
    replacement.write_text("next", encoding="utf-8")
    refreshed: list[bool] = []
    selected: list[bool] = []
    focused: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(
        tab,
        "_select_pending_path_if_ready",
        lambda: selected.append(True) or True,
    )
    monkeypatch.setattr(tab, "focus_view", lambda: focused.append(True))

    tab.restore_selection_after_removed_paths([removed], replacement)

    assert tab._pending_selection_path == replacement
    assert refreshed == [True]
    assert selected == [True]
    assert focused == [True]


def test_file_browser_tab_external_drop_warns_for_missing_destination(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    warnings: list[tuple[str, str]] = []
    started: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    monkeypatch.setattr(tab, "_start_copy_or_move", lambda *args, **kwargs: started.append(True))

    tab._handle_external_drop([tmp_path / "source.txt"], tmp_path / "missing", move=False)

    assert warnings == [("Drop failed", f"Destination {tmp_path / 'missing'} does not exist.")]
    assert started == []


def test_file_browser_tab_external_drop_blocks_moving_folder_into_itself(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    warnings: list[tuple[str, str]] = []
    started: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    monkeypatch.setattr(tab, "_start_copy_or_move", lambda *args, **kwargs: started.append(True))

    tab._handle_external_drop([source], nested, move=True)

    assert warnings == []
    assert started == []


def test_file_browser_tab_external_drop_copies_off_the_gui_thread(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """ドロップがワーカースレッド経由で完了し、UIが更新されることを確認する。

    以前はGUIスレッドで ``shutil`` を直接呼んでいたため、大きなファイルの
    ドロップでウィンドウが無応答になっていた。
    """
    source = tmp_path / "source.txt"
    source.write_text("payload", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    refreshed: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))

    assert tab._handle_external_drop([source], dest, move=False) is True
    # 開始時点ではまだ転送されていない（GUIスレッドをブロックしていない）。
    qtbot.waitUntil(lambda: (dest / "source.txt").exists(), timeout=5000)
    qtbot.waitUntil(lambda: refreshed == [True], timeout=5000)
    assert (dest / "source.txt").read_text(encoding="utf-8") == "payload"
    _quiesce(qtbot, tab)


def test_file_browser_tab_external_drop_into_subfolder_invalidates_target_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)
    monkeypatch.setattr(tab, "refresh", lambda: None)

    tab._handle_file_operation_finished(FileOperationResult([], [dest]))

    assert invalidated == [dest]


def test_file_browser_tab_external_move_invalidates_source_and_target_previews(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    source_parent = tmp_path / "source-parent"
    dest = tmp_path / "dest"
    source_parent.mkdir()
    dest.mkdir()
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)
    monkeypatch.setattr(tab, "refresh", lambda: None)

    tab._handle_file_operation_finished(FileOperationResult([], [dest, source_parent]))

    assert invalidated == [dest, source_parent]


def test_file_browser_tab_apply_rename_success(monkeypatch, qtbot, tmp_path: Path) -> None:
    original = tmp_path / "old.txt"
    original.write_text("old", encoding="utf-8")
    refreshed: list[bool] = []
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(
        tab, "_select_path", lambda path, *args, **kwargs: selected.append(path) or True
    )

    tab._apply_rename(original, "new.txt")

    assert not original.exists()
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "old"
    assert refreshed == [True]
    assert selected == [tmp_path / "new.txt"]


def test_file_browser_tab_apply_rename_ignores_unchanged_name(qtbot, tmp_path: Path) -> None:
    original = tmp_path / "old.txt"
    original.write_text("old", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    # An empty or unchanged name (e.g. the user pressed Escape) is a no-op.
    tab._apply_rename(original, "")
    tab._apply_rename(original, "old.txt")

    assert original.read_text(encoding="utf-8") == "old"


def test_file_browser_tab_apply_rename_warns_for_conflict(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    original = tmp_path / "old.txt"
    target = tmp_path / "target.txt"
    original.write_text("old", encoding="utf-8")
    target.write_text("target", encoding="utf-8")
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._apply_rename(original, "target.txt")

    assert warnings == [("Rename failed", f"{target} already exists.")]
    assert original.exists()


def test_file_browser_tab_apply_rename_warns_when_original_missing(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    # The editor captures the path eagerly, so a rename can be committed after
    # the file disappeared underneath us; the failure must surface as a warning.
    original = tmp_path / "gone.txt"
    warnings: list[tuple[str, str]] = []
    refreshed: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._apply_rename(original, "renamed.txt")

    assert len(warnings) == 1
    assert warnings[0][0] == "Rename failed"
    assert not (tmp_path / "renamed.txt").exists()
    assert refreshed == []


def test_file_browser_tab_apply_rename_clips_after_confirmation(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    from omnidesk.ui.file_operations import clip_child_name

    original = tmp_path / "src.txt"
    original.write_text("data", encoding="utf-8")
    long_name = "あ" * 500 + ".txt"
    expected = clip_child_name(tmp_path, long_name)
    questions: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "refresh", lambda: None)
    monkeypatch.setattr(tab, "_select_path", lambda path, *args, **kwargs: True)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda _parent, title, text, *args: (
            questions.append((title, text)) or QMessageBox.StandardButton.Ok
        ),
    )

    tab._apply_rename(original, long_name)

    assert len(questions) == 1
    assert (tmp_path / expected).exists()
    assert not original.exists()


def test_file_browser_tab_apply_rename_rejects_overlong_path_separator_name(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    # An over-long name whose separator is outside the clip range must be
    # rejected as a path-separator name, not silently clipped into a new name.
    original = tmp_path / "src.txt"
    original.write_text("data", encoding="utf-8")
    bad_name = "a" * 500 + "/other.txt"
    warnings: list[tuple[str, str]] = []
    questions: list[object] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args: questions.append(args) or QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._apply_rename(original, bad_name)

    # No clip confirmation was shown, and the rename was rejected.
    assert questions == []
    assert warnings == [("Rename failed", "Name must not contain path separators.")]
    assert original.exists()
    assert list(tmp_path.iterdir()) == [original]


def test_file_browser_tab_apply_rename_cancel_returns_to_edit(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    original = tmp_path / "src.txt"
    original.write_text("data", encoding="utf-8")
    long_name = "あ" * 500 + ".txt"
    reopened: list[tuple[Path, str | None]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        tab,
        "_begin_inline_edit",
        lambda path, *, seed_text=None: reopened.append((path, seed_text)) or True,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args: QMessageBox.StandardButton.Cancel,
    )

    tab._apply_rename(original, long_name)

    # Nothing renamed; editor reopened seeded with the user's original input.
    assert original.exists()
    assert reopened == [(original, long_name)]


def test_file_browser_tab_apply_rename_warns_on_conflict_after_clip(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    from omnidesk.ui.file_operations import clip_child_name

    original = tmp_path / "src.txt"
    original.write_text("data", encoding="utf-8")
    long_name = "あ" * 500 + ".txt"
    existing = tmp_path / clip_child_name(tmp_path, long_name)
    existing.write_text("existing", encoding="utf-8")
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args: QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._apply_rename(original, long_name)

    assert len(warnings) == 1
    assert warnings[0][0] == "Rename failed"
    assert original.exists()


def test_file_browser_tab_create_new_file_and_folder_success(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    refreshed: list[bool] = []
    selected: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(
        tab, "_select_path", lambda path, *args, **kwargs: selected.append(path) or True
    )
    names = iter([("created.txt", True), ("created-folder", True)])
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QInputDialog.getText",
        lambda *args, **kwargs: next(names),
    )

    tab._create_new_file()
    tab._create_new_folder()

    assert (tmp_path / "created.txt").is_file()
    assert (tmp_path / "created-folder").is_dir()
    assert refreshed == [True, True]
    assert selected == [tmp_path / "created.txt", tmp_path / "created-folder"]


def test_file_browser_tab_paste_copy_and_move_updates_clipboard_and_actions(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    copied = tmp_path / "copy.txt"
    moved = tmp_path / "move.txt"
    copied.write_text("copy", encoding="utf-8")
    moved.write_text("move", encoding="utf-8")
    operations: list[tuple[list[Path], Path, bool]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(
        tab,
        "_start_copy_or_move",
        lambda paths, dest_dir, *, move, **kwargs: operations.append((paths, dest_dir, move)),
    )

    tab._clipboard = {"paths": [copied], "mode": "copy"}
    tab._paste_into_current()
    assert tab._clipboard is not None  # コピーはクリップボードを保持する

    tab._clipboard = {"paths": [moved], "mode": "move"}
    tab._paste_into_current()

    assert operations == [([copied], tmp_path, False), ([moved], tmp_path, True)]
    # 切り取りは二重投入を防ぐため、ジョブ投入と同時にクリップボードを空にする。
    assert tab._clipboard is None


def test_file_browser_tab_paste_marks_partial_success_changed_dirs(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    changed: list[Path] = []
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_mark_changed_directories", lambda dirs: changed.extend(dirs))
    monkeypatch.setattr(tab, "refresh", lambda: None)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    # 一部失敗しても、実際に書き換わったディレクトリは変更済みとして扱う。
    tab._handle_file_operation_finished(FileOperationResult(["copy failed"], [tmp_path]))

    assert changed == [tmp_path]
    assert warnings == [("Operation issues", "copy failed")]


def test_file_browser_tab_copy_or_move_reports_errors_after_job(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    """転送の失敗が、ジョブ完了後にまとめて通知されることを確認する。"""
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    # 完了通知に続く refresh がテスト境界をまたがないよう、ここで止めておく。
    monkeypatch.setattr(tab, "refresh", lambda: None)

    # 存在しない元パスなので、ワーカー側で "Missing:" エラーになる。
    missing = tmp_path / "missing.txt"
    dest = tmp_path / "dest"
    dest.mkdir()
    tab._start_copy_or_move([missing], dest, move=False)

    qtbot.waitUntil(lambda: bool(warnings), timeout=5000)
    title, message = warnings[0]
    assert title == "Operation issues"
    assert "Missing" in message
    _quiesce(qtbot, tab)


def test_file_browser_tab_section_resize_emits_name_width(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._media_icon_mode = False

    with qtbot.waitSignal(tab.nameColumnWidthChanged, timeout=1000) as blocker:
        tab._handle_section_resized(0, 100, 512)

    assert blocker.args == [512]
    assert tab.name_column_width() == 512


def test_file_browser_tab_ctrl_enter_opens_selected_folder(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    selected = tmp_path / "selected"
    selected.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_index_path", lambda: selected)
    event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_Return,
        Qt.KeyboardModifier.ControlModifier,
    )

    with qtbot.waitSignal(tab.requestOpenInNewTab, timeout=1000) as blocker:
        tab.keyPressEvent(event)

    assert blocker.args == [selected]


def test_navigation_event_without_control_strips_ctrl_for_arrow_key() -> None:
    event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_Down,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )

    replacement = navigation_event_without_control(event)

    assert replacement is not None
    assert replacement.key() == Qt.Key.Key_Down
    assert replacement.modifiers() == Qt.KeyboardModifier.ShiftModifier


def test_navigation_event_without_control_ignores_non_navigation_key() -> None:
    event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_A,
        Qt.KeyboardModifier.ControlModifier,
    )

    assert navigation_event_without_control(event) is None


def test_navigation_cursor_action_maps_arrow_keys() -> None:
    assert navigation_cursor_action(Qt.Key.Key_Down) == QAbstractItemView.CursorAction.MoveDown
    assert navigation_cursor_action(Qt.Key.Key_A) is None


def test_tree_view_does_not_intercept_left_right_navigation(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    assert not tab._tree_view._select_single_navigation_target(Qt.Key.Key_Left)
    assert not tab._tree_view._select_single_navigation_target(Qt.Key.Key_Right)


def test_tile_view_allows_left_right_single_navigation(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    model = QStandardItemModel()
    for name in ("first", "second"):
        model.appendRow(QStandardItem(name))
    view = tab._tile_view
    view.setModel(model)
    selection_model = view.selectionModel()
    assert selection_model is not None
    selection_model.setCurrentIndex(
        model.index(0, 0), QItemSelectionModel.SelectionFlag.ClearAndSelect
    )

    assert view._select_single_navigation_target(Qt.Key.Key_Right)
    assert [index.row() for index in selection_model.selectedRows()] == [1]


def test_file_view_mouse_release_delegates_regular_buttons(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    calls: list[object] = []

    monkeypatch.setattr(QListView, "mouseReleaseEvent", lambda _self, event: calls.append(event))
    event = _MouseReleaseStub(Qt.MouseButton.LeftButton)

    view.mouseReleaseEvent(event)

    assert calls == [event]
    assert not event.accepted


def test_file_view_arrow_navigation_clears_extended_selection(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    model = QStandardItemModel()
    for name in ("first", "second", "third"):
        model.appendRow(QStandardItem(name))
    view = tab._tree_view
    view.setModel(model)
    first = model.index(0, 0)
    third = model.index(2, 0)
    selection_model = view.selectionModel()
    assert selection_model is not None
    selection_model.setCurrentIndex(first, QItemSelectionModel.SelectionFlag.ClearAndSelect)
    selection_model.select(third, QItemSelectionModel.SelectionFlag.Select)

    view.keyPressEvent(
        QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_Down,
            Qt.KeyboardModifier.NoModifier,
        )
    )

    selected_rows = [index.row() for index in selection_model.selectedRows()]
    assert selected_rows == [1]


def test_file_view_event_accepts_url_drag_enter(qtbot, tmp_path: Path) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source))])
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction | Qt.DropAction.TargetMoveAction
    view = tab._tile_view

    enter_event = QDragEnterEvent(
        QPoint(1, 1),
        actions,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    assert view.event(enter_event)
    assert enter_event.isAccepted()
    assert enter_event.dropAction() == Qt.DropAction.MoveAction


def test_file_view_drop_uses_controller_path_when_model_drop_is_rejected(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source))])
    event = _DropStub(mime)
    calls: list[tuple[list[Path], Path, bool]] = []
    monkeypatch.setattr(tab._tile_view, "indexAt", lambda _point: QModelIndex())
    monkeypatch.setattr(
        tab,
        "_handle_external_drop",
        lambda paths, target_dir, move: calls.append((paths, target_dir, move)) or True,
    )

    assert not tab._model.canDropMimeData(
        mime,
        Qt.DropAction.MoveAction,
        0,
        0,
        QModelIndex(),
    )
    assert tab._tile_view._handle_drop_event(event)

    assert calls == [([source], tmp_path, True)]
    assert event.accepted
    assert event.dropAction() == Qt.DropAction.MoveAction


def test_file_view_drag_paths_falls_back_to_drag_start_path(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    source = tmp_path / "source.txt"
    selected = tmp_path / "other.txt"
    view = tab._tile_view
    view._drag_start_path = source

    monkeypatch.setattr(view, "selected_paths", lambda: [])
    assert view._drag_paths() == [source]

    monkeypatch.setattr(view, "selected_paths", lambda: [selected])
    assert view._drag_paths() == [source]

    monkeypatch.setattr(view, "selected_paths", lambda: [source, selected])
    assert view._drag_paths() == [source, selected]


def test_file_view_reset_drag_state_clears_internal_drag_state(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    view._drag_start_path = tmp_path / "source.txt"
    view.setState(QAbstractItemView.State.DragSelectingState)
    update_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(view.viewport(), "update", lambda *args: update_calls.append(args))

    view._reset_drag_state()

    assert view._drag_start_path is None
    assert view.state() == QAbstractItemView.State.NoState
    assert update_calls == [()]


def test_file_view_clear_drag_selection_artifacts_keeps_drag_path(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    source = tmp_path / "source.txt"
    view._drag_start_path = source
    view.setState(QAbstractItemView.State.DragSelectingState)
    update_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(view.viewport(), "update", lambda *args: update_calls.append(args))

    view._clear_drag_selection_artifacts()

    assert view._drag_start_path == source
    assert view.state() == QAbstractItemView.State.NoState
    assert update_calls == [()]


def test_file_view_mouse_move_on_item_before_drag_threshold_does_not_select(
    monkeypatch, qtbot
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    view._drag_start_pos = QPointF(10, 10)
    view._drag_on_item = True
    view.setState(QAbstractItemView.State.NoState)
    started: list[Qt.DropAction] = []
    monkeypatch.setattr(view, "startDrag", lambda actions: started.append(actions))
    event = _MouseMoveStub(QPointF(12, 12))

    view.mouseMoveEvent(event)

    assert event.accepted
    assert started == []
    assert view.state() == QAbstractItemView.State.NoState


def test_file_view_drag_leave_resets_drag_state(qtbot, tmp_path: Path) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    view._drag_start_path = tmp_path / "source.txt"
    model = QStandardItemModel()
    model.appendRow(QStandardItem("target"))
    view.setModel(model)
    view._drop_target_index = model.index(0, 0)
    view.setState(QAbstractItemView.State.DragSelectingState)

    view.event(QEvent(QEvent.Type.DragLeave))

    assert view._drag_start_path is None
    assert not view._drop_target_index.isValid()
    assert view.state() == QAbstractItemView.State.NoState


def test_file_view_drop_target_highlight_tracks_directory_indexes(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    model = QStandardItemModel()
    for name in ("folder", "file.txt"):
        model.appendRow(QStandardItem(name))
    view.setModel(model)
    folder = tmp_path / "folder"
    file_path = tmp_path / "file.txt"
    updated: list[QRect] = []

    monkeypatch.setattr(
        view,
        "indexAt",
        lambda pos: model.index(0, 0) if pos.x() == 0 else model.index(1, 0),
    )
    monkeypatch.setattr(
        tab._model,
        "fileInfo",
        lambda index: _FakeFileInfo(
            folder if index.row() == 0 else file_path, is_dir=index.row() == 0
        ),
    )
    monkeypatch.setattr(view, "visualRect", lambda index: QRect(index.row() * 10, 0, 10, 10))
    monkeypatch.setattr(view.viewport(), "update", lambda rect: updated.append(QRect(rect)))

    view._update_drop_target_highlight(QPoint(0, 0))

    assert view._is_drop_target_index(model.index(0, 0))
    assert updated == [QRect(0, 0, 10, 10)]

    view._update_drop_target_highlight(QPoint(1, 0))

    assert not view._drop_target_index.isValid()
    assert updated[-1] == QRect(0, 0, 10, 10)


def test_file_view_drop_target_highlight_ignores_initial_file_index(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    view = tab._tile_view
    model = QStandardItemModel()
    model.appendRow(QStandardItem("file.txt"))
    view.setModel(model)
    updated: list[QRect] = []

    monkeypatch.setattr(view, "indexAt", lambda _pos: model.index(0, 0))
    monkeypatch.setattr(
        tab._model,
        "fileInfo",
        lambda _index: _FakeFileInfo(tmp_path / "file.txt", is_dir=False),
    )
    monkeypatch.setattr(view.viewport(), "update", lambda rect: updated.append(QRect(rect)))

    view._update_drop_target_highlight(QPoint(0, 0))

    assert not view._drop_target_index.isValid()
    assert updated == []


def test_file_browser_tab_tree_delegate_marks_only_drop_target_selected(monkeypatch, qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._DropTargetItemDelegate, tab._tree_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow([QStandardItem("folder"), QStandardItem("detail")])
    model.appendRow([QStandardItem("other"), QStandardItem("detail")])
    target = model.index(0, 0)
    other = model.index(1, 0)
    tab._tree_view.setModel(model)
    tab._tree_view._drop_target_index = target
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 120, 20)
    option.palette = tab._tree_view.palette()
    option.widget = tab._tree_view
    pixmap = QPixmap(option.rect.size())
    painter = QPainter(pixmap)
    states: list[QStyle.StateFlag] = []

    def capture_paint(_self, _painter, painted_option, _index) -> None:
        states.append(painted_option.state)

    monkeypatch.setattr(file_browser_delegates_module.QStyledItemDelegate, "paint", capture_paint)

    delegate.paint(painter, option, target)
    delegate.paint(painter, option, other)
    painter.end()

    assert states[0] & QStyle.StateFlag.State_Selected
    assert not states[1] & QStyle.StateFlag.State_Selected


def test_file_browser_tab_tile_delegate_uses_highlight_for_drop_target(qtbot) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    delegate = cast(
        file_browser_delegates_module._TwoLineTileNameDelegate, tab._tile_view.itemDelegate()
    )
    model = QStandardItemModel()
    model.appendRow(QStandardItem("folder"))
    index = model.index(0, 0)
    tab._tile_view.setModel(model)
    tab._tile_view._drop_target_index = index
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 184, 222)
    option.decorationSize = QSize(160, 160)
    option.fontMetrics = tab._tile_view.fontMetrics()
    option.palette = tab._tile_view.palette()
    option.widget = tab._tile_view
    _, text_rect = delegate._tile_rects(option)
    pixmap = QPixmap(option.rect.size())
    pixmap.fill(option.palette.base().color())
    painter = QPainter(pixmap)

    delegate.paint(painter, option, index)
    painter.end()

    image = pixmap.toImage()
    assert image.pixelColor(text_rect.center()) == option.palette.highlight().color()


def test_file_browser_tab_selection_changed_repaints_selected_and_deselected(
    monkeypatch, qtbot
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    model = QStandardItemModel()
    for name in ("first.txt", "second.txt"):
        model.appendRow(QStandardItem(name))
    view = tab._tree_view
    tab._media_icon_mode = False
    view.setModel(model)
    updated: list[QRect] = []
    monkeypatch.setattr(view.viewport(), "update", lambda rect: updated.append(QRect(rect)))
    monkeypatch.setattr(
        view,
        "visualRect",
        lambda index: QRect(index.row() * 10, 0, 10, 10),
    )
    selected = QItemSelection(model.index(1, 0), model.index(1, 0))
    deselected = QItemSelection(model.index(0, 0), model.index(0, 0))

    tab._handle_selection_changed(selected, deselected)

    assert len(updated) == 2
    assert all(rect.isValid() for rect in updated)


def test_file_browser_tab_tile_selection_changed_repaints_entire_viewport(
    monkeypatch, qtbot
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    model = QStandardItemModel()
    for name in ("first.txt", "second.txt"):
        model.appendRow(QStandardItem(name))
    view = tab._tile_view
    tab._media_icon_mode = True
    view.setModel(model)
    update_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(view.viewport(), "update", lambda *args: update_calls.append(args))
    selected = QItemSelection(model.index(1, 0), model.index(1, 0))
    deselected = QItemSelection(model.index(0, 0), model.index(0, 0))

    tab._handle_selection_changed(selected, deselected)

    assert update_calls == [()]


def test_file_browser_tab_copy_and_cut_selected_update_clipboard(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [source])

    tab._copy_selected()
    assert tab._clipboard == {"paths": [source], "mode": "copy"}

    tab._cut_selected()
    assert tab._clipboard == {"paths": [source], "mode": "move"}


def test_file_browser_tab_clipboard_visual_mode_matches_normalized_path(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    model = QStandardItemModel()
    model.appendRow(QStandardItem(source.name))
    index = model.index(0, 0)
    monkeypatch.setattr(tab._model, "filePath", lambda _index: str(source))
    monkeypatch.setattr(tab._clipboard_controller, "repaint_paths", lambda _paths: None)
    monkeypatch.setattr(tab, "_update_action_states", lambda: None)

    tab._set_clipboard({"paths": [source], "mode": "copy"})
    assert tab._clipboard_visual_mode_for_index(index) == "copy"

    tab._set_clipboard({"paths": [source], "mode": "move"})
    assert tab._clipboard_visual_mode_for_index(index) == "move"

    tab._set_clipboard({"paths": [tmp_path / "other.txt"], "mode": "copy"})
    assert tab._clipboard_visual_mode_for_index(index) is None


def test_file_browser_tab_clipboard_path_normalization_does_not_resolve_symlinks(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)

    def fail_resolve(self, *args, **kwargs):
        raise AssertionError(f"should not resolve {self}")

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    normalized = tab._normalise_clipboard_path(tmp_path / "link.txt")

    assert normalized.is_absolute()
    assert normalized.name == "link.txt"


def test_file_browser_tab_set_clipboard_repaints_previous_and_current_targets(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    previous = tmp_path / "previous.txt"
    current = tmp_path / "current.txt"
    repainted: list[set[Path]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._clipboard = {"paths": [previous], "mode": "copy"}
    monkeypatch.setattr(
        tab._clipboard_controller,
        "repaint_paths",
        lambda paths: repainted.append(paths),
    )
    monkeypatch.setattr(tab, "_update_action_states", lambda: None)

    tab._set_clipboard({"paths": [current], "mode": "move"})

    assert tab._clipboard == {"paths": [current], "mode": "move"}
    assert repainted == [
        {
            tab._normalise_clipboard_path(previous),
            tab._normalise_clipboard_path(current),
        }
    ]


def test_file_browser_tab_set_clipboard_none_repaints_previous_target(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    previous = tmp_path / "previous.txt"
    repainted: list[set[Path]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._clipboard = {"paths": [previous], "mode": "move"}
    monkeypatch.setattr(
        tab._clipboard_controller,
        "repaint_paths",
        lambda paths: repainted.append(paths),
    )
    monkeypatch.setattr(tab, "_update_action_states", lambda: None)

    tab._set_clipboard(None)

    assert tab._clipboard is None
    assert tab._clipboard_path_set == set()
    assert repainted == [{tab._normalise_clipboard_path(previous)}]


def test_file_browser_tab_delete_selected_confirms_deletes_and_refreshes(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    refreshed: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [source])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: tmp_path)
    monkeypatch.setattr(tab, "refresh", lambda: refreshed.append(True))
    monkeypatch.setattr(tab, "_select_pending_path_if_ready", lambda: False)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )

    tab._delete_selected()

    qtbot.waitUntil(lambda: not tab._file_operation_jobs, timeout=3000)
    assert not source.exists()
    assert tab._pending_selection_path == tmp_path
    # 削除後に選び直す項目は画面中央へ寄せる。
    assert tab._pending_selection_scroll_hint == QAbstractItemView.ScrollHint.PositionAtCenter
    assert refreshed == [True]


def test_file_browser_tab_drop_move_out_of_current_directory_centers_replacement(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """タブ内D&Dで現在のディレクトリから出す移動でも、直前の項目を中央へ寄せる。"""
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    replacement = tmp_path / "keep.txt"
    replacement.write_text("keep", encoding="utf-8")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: replacement)
    started: list[tuple[list[Path], Path, bool, list[Path] | None]] = []
    monkeypatch.setattr(
        tab,
        "_start_copy_or_move",
        lambda sources, target, *, move, select_after=None, on_finished=None: started.append(
            (sources, target, move, select_after)
        ),
    )

    assert tab._handle_external_drop([source], dest_dir, True)

    assert started == [([source], dest_dir, True, [replacement])]


def test_file_browser_tab_drop_move_into_current_directory_keeps_selection(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """現在のディレクトリへ入ってくる移動では、代替選択を差し込まない。"""
    external = tmp_path / "outside"
    external.mkdir()
    source = external / "source.txt"
    source.write_text("source", encoding="utf-8")
    current = tmp_path / "current"
    current.mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(current)
    started: list[list[Path] | None] = []
    monkeypatch.setattr(
        tab,
        "_start_copy_or_move",
        lambda sources, target, *, move, select_after=None, on_finished=None: started.append(
            select_after
        ),
    )

    assert tab._handle_external_drop([source], current, True)

    assert started == [None]


def test_file_browser_tab_delete_selected_runs_outside_gui_thread(
    monkeypatch,
    qtbot,
) -> None:
    started = Event()
    release = Event()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [Path("source.txt")])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: None)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )

    def execute(request, **kwargs):
        started.set()
        release.wait(timeout=3)
        return FileOperationResult([], [])

    monkeypatch.setattr("omnidesk.ui.file_operation_jobs.execute_file_operation", execute)

    tab._delete_selected()

    assert started.wait(timeout=1)
    assert tab._file_operation_jobs
    release.set()
    qtbot.waitUntil(lambda: not tab._file_operation_jobs, timeout=3000)


def test_file_browser_tab_delete_selected_ignores_reentrant_confirmation(
    monkeypatch,
    qtbot,
) -> None:
    questions: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [Path("source.txt")])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: None)

    def question(*args, **kwargs):
        questions.append(True)
        tab._delete_selected()
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        question,
    )

    tab._delete_selected()

    assert questions == [True]
    assert not tab._delete_confirmation_open


def test_file_browser_tab_delete_then_go_up_invalidates_folder_preview(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    source = child / "source.jpg"
    source.write_text("source", encoding="utf-8")
    invalidated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(child)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [source])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: None)
    monkeypatch.setattr(tab._model, "invalidate_folder_thumbnail_preview", invalidated.append)
    monkeypatch.setattr(
        file_browser_navigation_controller_module,
        "directory_fingerprint_changed",
        lambda path, previous: False,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )

    tab._delete_selected()
    qtbot.waitUntil(lambda: not tab._file_operation_jobs, timeout=3000)
    tab.go_up()

    assert invalidated == [child]


def test_file_browser_tab_delete_selected_warns_when_delete_reports_errors(
    monkeypatch,
    qtbot,
) -> None:
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [Path("missing.txt")])
    monkeypatch.setattr(tab, "_selection_path_before_deleted_items", lambda paths: None)
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_operation_jobs.execute_file_operation",
        lambda request, **kwargs: FileOperationResult(["delete failed"], []),
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._delete_selected()

    qtbot.waitUntil(lambda: not tab._file_operation_jobs, timeout=3000)
    assert warnings == [("Move to Trash failed", "delete failed")]


def test_file_browser_tab_execute_command_warns_when_start_fails(monkeypatch, qtbot) -> None:
    warnings: list[tuple[str, str]] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        tab._address_bar_controller,
        "resolve_program",
        lambda program: ("C:/bin/tool.exe", False),
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QProcess.startDetached",
        lambda *args, **kwargs: (False, 0),
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.command_runner.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    tab._execute_address_command("tool --flag")

    assert warnings == [("Command", "Failed to start:\ntool --flag")]


def test_file_browser_tab_request_settled_thumbnails_resets_scrolling(
    monkeypatch,
    qtbot,
) -> None:
    calls: list[bool] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._is_scrolling_for_thumbnails = True
    monkeypatch.setattr(
        tab,
        "_request_visible_thumbnails",
        lambda scrolling=False: calls.append(scrolling),
    )

    tab._request_settled_thumbnails()

    assert not tab._is_scrolling_for_thumbnails
    assert calls == [False]


def test_file_browser_tab_request_visible_thumbnails_batches_idle_work(
    monkeypatch,
    qtbot,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._is_active = True
    monkeypatch.setattr(tab, "_visible_tile_indexes", lambda _view: [QModelIndex()])
    calls: list[tuple[int | None, bool]] = []

    def set_visible_thumbnail_targets(indexes, *, request_limit=None, allow_folder_preview=True):
        calls.append((request_limit, allow_folder_preview))
        return 1

    monkeypatch.setattr(
        tab._model,
        "set_visible_thumbnail_targets",
        set_visible_thumbnail_targets,
    )

    tab._request_visible_thumbnails(scrolling=False)

    assert calls == [(6, True)]
    assert tab._thumbnail_idle_batch_timer.isActive()

    tab._thumbnail_idle_batch_timer.stop()
    calls.clear()
    tab._request_visible_thumbnails(scrolling=True)

    assert calls == [(6, False)]
    assert not tab._thumbnail_idle_batch_timer.isActive()


def test_file_browser_tab_selection_status_uses_cached_item_counts(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected.txt"
    selected.write_bytes(b"abc")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    qtbot.wait(100)
    tab._status_folder_count = 4
    tab._status_file_count = 5
    monkeypatch.setattr(tab, "_request_status_item_counts", lambda _path: None)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [selected])
    monkeypatch.setattr(
        file_browser_status_controller_module,
        "directory_item_counts",
        lambda _path: (_ for _ in ()).throw(AssertionError("must not scan")),
    )
    statuses: list[object] = []
    tab.statusChanged.connect(statuses.append)

    tab._update_action_states()

    status = cast(BrowserStatus, statuses[-1])
    assert status.folder_count == 4
    assert status.file_count == 5
    assert status.selected_count == 1
    assert status.selected_file_size == 3


def test_file_browser_tab_directory_loaded_updates_status_item_counts(
    monkeypatch,
    qtbot,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._is_active = True
    monkeypatch.setattr(
        file_browser_status_controller_module, "directory_item_counts", lambda _path: (2, 3)
    )
    monkeypatch.setattr(tab, "_selected_paths", lambda: [])
    statuses: list[BrowserStatus] = []
    tab.statusChanged.connect(lambda status: statuses.append(cast(BrowserStatus, status)))

    tab._on_directory_loaded("")

    qtbot.waitUntil(lambda: bool(statuses) and statuses[-1].total_count == 5, timeout=1000)
    status = statuses[-1]
    assert tab._status_folder_count == 2
    assert tab._status_file_count == 3
    assert status.total_count == 5


def test_file_browser_tab_request_status_counts_keeps_previous_counts_until_ready(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected.txt"
    selected.write_bytes(b"abc")

    class NoopThreadPool:
        def __init__(self) -> None:
            self.jobs: list[tuple[object, int]] = []

        def start(self, job: object, priority: int = 0) -> None:
            self.jobs.append((job, priority))

    pool = NoopThreadPool()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._is_active = True
    tab._status_folder_count = 8
    tab._status_file_count = 13
    tab._status_count_pool = cast(QThreadPool, pool)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [selected])
    statuses: list[BrowserStatus] = []
    tab.statusChanged.connect(lambda status: statuses.append(cast(BrowserStatus, status)))

    tab._request_status_item_counts(tmp_path)

    # 件数集計はサムネイルの待ち行列より先に取り出されるべき優先度で投入する。
    assert pool.jobs
    assert pool.jobs[0][1] == job_priority.STATUS
    assert tab._status_folder_count == 8
    assert tab._status_file_count == 13
    assert statuses == []


def test_file_browser_tab_activate_restarts_cancelled_status_count_job(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    requested: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    tab._is_active = True
    tab._status_count_jobs[1] = cast(
        file_browser_status_controller_module._DirectoryCountJob,
        type("CancelableJob", (), {"cancel": lambda self: None})(),
    )
    monkeypatch.setattr(
        tab._status_controller,
        "request_counts",
        lambda path, _callback: requested.append(path),
    )

    tab.deactivate()
    tab.activate()

    assert tab._is_active
    assert requested == [tmp_path]


def test_file_browser_tab_async_status_counts_keep_current_selection(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected.txt"
    selected.write_bytes(b"abc")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab._current_path = tmp_path
    tab._status_count_generation = 7
    monkeypatch.setattr(tab, "_selected_paths", lambda: [selected])
    statuses: list[BrowserStatus] = []
    tab.statusChanged.connect(lambda status: statuses.append(cast(BrowserStatus, status)))

    tab._handle_status_item_counts_ready(str(tmp_path), 7, 2, 3)

    status = statuses[-1]
    assert status.folder_count == 2
    assert status.file_count == 3
    assert status.selected_count == 1
    assert status.selected_file_size == 3


class _FakeFileInfo:
    def __init__(self, path: Path, *, is_dir: bool) -> None:
        self._path = path
        self._is_dir = is_dir

    def isDir(self) -> bool:
        return self._is_dir

    def isFile(self) -> bool:
        return not self._is_dir

    def absoluteFilePath(self) -> str:
        return str(self._path)


def test_file_browser_tab_handle_current_changed_emits_for_directory(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(
        tab._model,
        "fileInfo",
        lambda _index: _FakeFileInfo(tmp_path, is_dir=True),
    )

    with qtbot.waitSignal(tab.directoryChanged, timeout=1000) as blocker:
        tab._handle_current_changed(tab._model.index(str(tmp_path)), tab._model.index(""))

    assert blocker.args == [tmp_path]


def test_file_browser_tab_delete_hides_rows_without_waiting_for_the_watcher(
    qtbot,
    tmp_path: Path,
) -> None:
    """削除完了時に、モデルの再走査を待たずに行を伏せること。

    元モデルはディレクトリの変更通知を受けてから走査し直すため、行が消えるまでは
    待ちが入る（旧実装の QFileSystemModel では全体を作り直すため、7,500件で
    実測950ms かかっていた）。削除はこちらが実行して結果も確認できるので、
    待つ理由がない。
    """
    target = tmp_path / "gone.txt"
    target.write_text("x", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    hidden: list[list[Path]] = []
    tab._model.hide_removed_paths = lambda paths: hidden.append(list(paths)) or len(list(paths))

    target.unlink()
    tab._hide_paths_that_left_current_directory(
        FileOperationRequest([target, tmp_path / "keep.txt"], None, "delete")
    )

    # 実際にディスクから消えたものだけを伏せる（一部失敗した操作でも取り違えない）。
    assert hidden == [[target]]


def test_file_browser_tab_copy_does_not_hide_source_rows(qtbot, tmp_path: Path) -> None:
    """コピーは元の行を消さないので、伏せる対象にしないこと。"""
    source = tmp_path / "src.txt"
    source.write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    hidden: list[list[Path]] = []
    tab._model.hide_removed_paths = lambda paths: hidden.append(list(paths)) or 0

    tab._hide_paths_that_left_current_directory(
        FileOperationRequest([source], tmp_path / "dest", "copy")
    )

    assert hidden == []


def test_navigation_edge_row_maps_home_and_end() -> None:
    assert navigation_edge_row(Qt.Key.Key_Home, 10) == 0
    assert navigation_edge_row(Qt.Key.Key_End, 10) == 9
    # 対象外のキーと空のビューでは何も返さない。
    assert navigation_edge_row(Qt.Key.Key_Down, 10) is None
    assert navigation_edge_row(Qt.Key.Key_End, 0) is None


def test_end_key_reaches_the_last_row_before_layout_finishes(qtbot, tmp_path: Path) -> None:
    """レイアウトが終わる前でも End が最終行へ届くこと。

    タイル表示（``QListView`` の ``Batched`` レイアウト）では、``moveCursor`` に
    任せると「レイアウト済みの最終行」＝バッチ境界（既定128行目）で止まる。
    大きなフォルダを開いた直後に End を押すと末尾へ行けなかった。
    """
    entry_count = tile_layout_batch_size() * 3
    for index in range(entry_count):
        (tmp_path / f"f{index:05d}.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    tab.navigate_to(tmp_path)
    qtbot.waitUntil(lambda: tab._model.rowCount() == entry_count, timeout=5000)

    view = tab._active_view()
    view.keyPressEvent(
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_End, Qt.KeyboardModifier.NoModifier)
    )

    assert view.currentIndex().row() == entry_count - 1

    view.keyPressEvent(
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.NoModifier)
    )

    assert view.currentIndex().row() == 0


def tile_layout_batch_size() -> int:
    """タイル表示のレイアウトバッチ幅（テストの意図を読みやすくするための別名）。"""
    from omnidesk.ui.file_browser.views import _FileTileView

    return _FileTileView.LAYOUT_BATCH_SIZE


def test_forced_refresh_waits_for_the_scan_to_finish(qtbot, tmp_path: Path) -> None:
    """明示的な再読込は、走査結果が反映されてから並べ替えと選択復元を行うこと。

    時間で待つ実装だと、走査が遅いときに古い一覧のまま仕上げが走ってしまう。
    """
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    qtbot.waitUntil(lambda: tab._model.rowCount() == 1, timeout=5000)

    rows_when_completed: list[int] = []
    original = tab._complete_refresh
    tab._complete_refresh = lambda target, *, force=False: (
        rows_when_completed.append(tab._model.rowCount()),
        original(target, force=force),
    )[1]

    # 再読込の直前にファイルを増やす。仕上げの時点で新しい件数が見えているはず。
    (tmp_path / "b.txt").write_text("x", encoding="utf-8")
    tab.refresh(force=True)

    qtbot.waitUntil(lambda: bool(rows_when_completed), timeout=5000)
    assert rows_when_completed == [2]
    assert tab._deferred_refresh_target is None


def test_broken_symlink_that_failed_to_delete_is_not_hidden(qtbot, tmp_path: Path) -> None:
    """リンク切れの削除に失敗したら、行を伏せないこと。

    ``Path.exists()`` はリンク先を辿るのでリンク切れでは False になる。それで
    判定すると、削除に失敗して実際には残っているエントリまで「消えた」と
    誤判定して画面から消してしまう。
    """
    broken = tmp_path / "broken"
    try:
        broken.symlink_to(tmp_path / "no-such-target")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"シンボリックリンクを作成できません: {exc}")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    hidden: list[list[Path]] = []
    tab._model.hide_removed_paths = lambda paths: hidden.append(list(paths)) or 0

    # 削除は失敗し、リンク自体はまだ残っている。
    tab._hide_paths_that_left_current_directory(FileOperationRequest([broken], None, "delete"))

    assert hidden == []


def test_forced_refresh_timeout_abandons_instead_of_finishing(
    monkeypatch, qtbot, tmp_path: Path
) -> None:
    """完了通知が来ないまま時間切れになっても、仕上げてしまわないこと。

    単に走査が遅いだけのとき（UNC、スピンダウンした外付けドライブなど）に
    時間で仕上げると、古い一覧のまま並べ替えと選択復元が走る。
    """
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    source = tab._source_model
    # 開いた直後の追いつき走査まで終える。行が出ただけで進むと、その完了通知が
    # 保険タイマーより先に届き、再読込が正しく仕上がってしまう。
    qtbot.waitUntil(
        lambda: (
            tab._model.rowCount() == 1
            and source.last_completed_scan_generation == source.scan_generation
        ),
        timeout=5000,
    )
    tab._model.stop_watching()
    completions: list[Path] = []
    monkeypatch.setattr(
        tab, "_complete_refresh", lambda target, *, force=False: completions.append(target)
    )
    # 完了通知が来ない状況を作り、保険タイマーだけを即発火させる。
    monkeypatch.setattr(tab._model, "rescan", lambda: None)
    tab._deferred_refresh_timer.setInterval(0)

    tab.refresh(force=True)

    qtbot.waitUntil(lambda: tab._deferred_refresh_target is None, timeout=3000)
    assert completions == []
    assert not tab._sort_refresh_controller.active


def _wait_for_directory_load(qtbot, tab: FileBrowserTab, path: Path) -> None:
    """走査結果が反映されるまで待つ。"""
    qtbot.waitUntil(
        lambda: (
            {entry.name for entry in tab._source_model.entries()}
            == {child.name for child in path.iterdir()}
        ),
        timeout=3000,
    )


def test_activation_ignores_stale_index_instead_of_opening_current_directory(
    monkeypatch,
    qtbot,
    tmp_path: Path,
) -> None:
    """行が消えた直後の古いインデックスで、カレントディレクトリを開かないこと。

    以前は空パスが ``Path(".")`` になり、インストール先フォルダが
    エクスプローラーで開いてしまっていた。
    """
    opened: list[Path] = []
    navigated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    monkeypatch.setattr(tab, "_open_file", opened.append)
    monkeypatch.setattr(tab, "navigate_to", lambda path: navigated.append(path) or True)

    tab._handle_index_activated(QModelIndex())

    assert opened == []
    assert navigated == []
    _quiesce(qtbot, tab)


def test_activation_signal_opens_folder_only_once(monkeypatch, qtbot, tmp_path: Path) -> None:
    """フォルダを開く経路が ``activated`` の1本だけになっていること。

    ``doubleClicked`` と ``activated`` の両方をつないでいたため、1回の
    ダブルクリックでハンドラが2回走っていた。2回目は最初の遷移で作り直された
    行に対する古いインデックスを受け取り、空パス（＝カレントディレクトリ）を
    エクスプローラーで開いてしまっていた。``activated`` はダブルクリックでも
    Enterでも出るので、こちらだけで両方を賄える。
    """
    child = tmp_path / "child"
    child.mkdir()
    navigated: list[Path] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    monkeypatch.setattr(tab, "navigate_to", lambda path: navigated.append(path) or True)

    index = tab._model.index(str(child))
    for view in (tab._tile_view, tab._tree_view):
        navigated.clear()
        view.doubleClicked.emit(index)
        assert navigated == []
        view.activated.emit(index)
        assert navigated == [child]

    _quiesce(qtbot, tab)


def test_external_removal_keeps_tile_scroll_position(qtbot, tmp_path: Path) -> None:
    """外部からファイルが消えても、タイル表示のスクロール位置が飛ばないこと。

    タイル表示は Batched レイアウトなので、行が減るとレイアウトがやり直され、
    途中の小さいスクロール範囲へ現在値が丸められていた。再生中の動画を外部
    アプリで移動しただけで、見ていた位置が上へ飛ぶ原因だった。
    """
    for number in range(300):
        (tmp_path / f"f{number:03d}.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.wait(100)

    view = tab._active_view()
    assert isinstance(view, QListView)
    scroll_bar = view.verticalScrollBar()
    assert scroll_bar is not None
    scroll_bar.setValue(scroll_bar.maximum() // 2)
    qtbot.wait(50)
    before = scroll_bar.value()
    assert before > 0

    (tmp_path / "f150.txt").unlink()
    tab._source_model.refresh()
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.wait(100)

    assert scroll_bar.value() == before
    _quiesce(qtbot, tab)


def test_explicit_scroll_wins_over_remembered_position(qtbot, tmp_path: Path) -> None:
    """明示的なスクロール（選択の復元など）は、覚えた位置に上書きされないこと。"""
    for number in range(300):
        (tmp_path / f"f{number:03d}.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.wait(100)

    scroll_bar = tab._tile_view.verticalScrollBar()
    assert scroll_bar is not None
    scroll_bar.setValue(scroll_bar.maximum() // 2)
    qtbot.wait(50)
    tab._tile_view._scroll_keeper.remember()

    assert tab._select_path(tmp_path / "f000.txt", QAbstractItemView.ScrollHint.PositionAtTop)

    assert tab._tile_view._scroll_keeper.pending_value is None
    _quiesce(qtbot, tab)


@pytest.mark.parametrize("scenario", ["center", "right", "repeat", "scroll", "delete"])
def test_width_change_keeps_visible_item_position(qtbot, tmp_path: Path, scenario) -> None:
    """画面の回転などで幅が変わっても、見えていた項目が同じ位置に表示されること。"""
    for number in range(300):
        (tmp_path / f"f{number:03d}.txt").write_text("x", encoding="utf-8")
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(1000, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.wait(100)

    view = tab._tile_view
    scroll_bar = view.verticalScrollBar()
    assert scroll_bar is not None
    scroll_bar.setValue(scroll_bar.maximum() // 2)
    qtbot.wait(50)
    current = view.indexAt(QPoint(view.viewport().width() // 2, view.viewport().height() // 2))
    assert current.isValid()
    if scenario != "center":
        y = view.visualRect(current).center().y()
        current = next(
            idx
            for x in range(view.viewport().width() - 1, 0, -8)
            if (idx := view.indexAt(QPoint(x, y))).isValid()
        )
        assert view.visualRect(current).center().x() > 600
    view.setCurrentIndex(current)
    name = current.data()
    anchor_y = view.visualRect(current).top()

    tab.resize(600, 1000)  # 縦向きへの回転に相当
    if scenario == "repeat":
        tab.resize(750, 800)
        tab.resize(510, 850)
    elif scenario == "scroll":
        target = view.model().index(0, 0)
        view.scrollTo(target, QAbstractItemView.ScrollHint.PositionAtTop)
        assert not view._resize_scroll_anchor.pending
    elif scenario == "delete":
        (tmp_path / "f299.txt").unlink()
        _wait_for_directory_load(qtbot, tab, tmp_path)
        qtbot.waitUntil(lambda: not view._layout_update_guard.active)

    def anchored() -> None:
        if scenario == "scroll":
            assert scroll_bar.value() == 0
            return
        index = view.currentIndex()
        assert index.data() == name
        assert view.visualRect(index).top() == anchor_y

    qtbot.waitUntil(anchored, timeout=3000)
    _quiesce(qtbot, tab)
    anchored()


def test_folder_deletion_only_paints_the_settled_center_position(qtbot, tmp_path: Path) -> None:
    """削除後の途中のスクロール位置を描画せず、隣のフォルダを中央に戻す。"""
    for number in range(400):
        (tmp_path / f"folder{number:03d}").mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    view = tab._tile_view
    # 多数のバッチに分けて、途中で描画イベントが入る条件を作る。
    view.setBatchSize(16)
    deleted = tmp_path / "folder200"
    replacement = tmp_path / "folder199"
    assert tab._select_path(deleted, QAbstractItemView.ScrollHint.PositionAtCenter)
    qtbot.wait(800)
    bar = view.verticalScrollBar()
    assert bar is not None and bar.value() > 0
    painted_positions: list[int] = []

    class PaintObserver(QObject):
        def eventFilter(self, watched, event) -> bool:  # noqa: N802
            # 保留中の描画は、保留を始めたときの画像で差し替えられる。
            if event.type() == QEvent.Type.Paint and not view._layout_update_guard.active:
                painted_positions.append(bar.value())
            return False

    observer = PaintObserver(view)
    view.viewport().installEventFilter(observer)
    deleted.rmdir()
    tab._model.hide_removed_paths([deleted])
    assert view._layout_update_guard.active
    tab._handle_file_operation_finished(
        FileOperationResult([], [tmp_path]), select_after=[replacement]
    )
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.waitUntil(lambda: not view._layout_update_guard.active, timeout=3000)
    qtbot.wait(800)

    assert tab._selected_paths() == [replacement]
    rect = view.visualRect(tab._model.index(str(replacement)))
    assert abs(rect.center().y() - view.viewport().rect().center().y()) <= 2
    assert painted_positions
    # 最終位置だけを調べると、途中で先頭へ飛んで戻る不具合を見逃す。
    assert max(painted_positions) - min(painted_positions) <= 2
    _quiesce(qtbot, tab)


def test_folder_deletion_after_watcher_rescan_does_not_paint_partial_layout(
    qtbot, tmp_path: Path
) -> None:
    """監視の再走査が先に行を消した後の refresh で、途中のレイアウトを描画しない。

    ゴミ箱への移動に時間がかかると、ジョブ完了より先に再走査が行を消す。
    そのあとの refresh が無条件にタイルを再レイアウトさせていたため、保留なしの
    分割レイアウトが走り、スクロール位置が丸められた途中の画面が一瞬描画されていた。
    """
    for number in range(400):
        (tmp_path / f"folder{number:03d}").mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    view = tab._tile_view
    # 多数のバッチに分けて、途中で描画イベントが入る条件を作る。
    view.setBatchSize(16)
    deleted = tmp_path / "folder200"
    replacement = tmp_path / "folder199"
    assert tab._select_path(deleted, QAbstractItemView.ScrollHint.PositionAtCenter)
    qtbot.wait(800)
    bar = view.verticalScrollBar()
    assert bar is not None and bar.value() > 0

    # ジョブ完了より先に、監視の再走査で行が消える。
    deleted.rmdir()
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.waitUntil(lambda: not view._layout_update_guard.active, timeout=3000)
    qtbot.wait(300)
    settled_before_finish = bar.value()
    painted_positions: list[int] = []

    class PaintObserver(QObject):
        def eventFilter(self, watched, event) -> bool:  # noqa: N802
            # 保留中の描画は、保留を始めたときの画像で差し替えられる。
            if event.type() == QEvent.Type.Paint and not view._layout_update_guard.active:
                painted_positions.append(bar.value())
            return False

    observer = PaintObserver(view)
    view.viewport().installEventFilter(observer)
    tab._model.hide_removed_paths([deleted])
    tab._handle_file_operation_finished(
        FileOperationResult([], [tmp_path]), select_after=[replacement]
    )
    qtbot.waitUntil(lambda: not view._layout_update_guard.active, timeout=3000)
    qtbot.wait(800)

    assert tab._selected_paths() == [replacement]
    settled_after_finish = bar.value()
    # 描画されてよいのは、完了前の位置と、代わりの項目を中央へ寄せた最終位置だけ。
    assert all(
        abs(value - settled_before_finish) <= 2 or abs(value - settled_after_finish) <= 2
        for value in painted_positions
    ), painted_positions
    _quiesce(qtbot, tab)


def test_resort_keeps_tile_scroll_position(qtbot, tmp_path: Path) -> None:
    """並べ替え直し（``layoutChanged``）で、タイルのスクロール位置が先頭へ飛ばない。

    コピー中のフォルダは再走査のたびに更新日時が変わり、動的ソートが並べ替え直す。
    そのたびに分割レイアウトでスクロール値が丸められ、戻らないままになっていた。
    """
    for number in range(400):
        (tmp_path / f"folder{number:03d}").mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    view = tab._tile_view
    view.setBatchSize(16)
    assert tab._select_path(tmp_path / "folder200", QAbstractItemView.ScrollHint.PositionAtCenter)
    qtbot.wait(800)
    bar = view.verticalScrollBar()
    assert bar is not None
    before = bar.value()
    assert before > 0

    tab._model.invalidate()
    qtbot.waitUntil(lambda: not view._layout_update_guard.active, timeout=3000)
    qtbot.wait(300)

    assert abs(bar.value() - before) <= 2
    _quiesce(qtbot, tab)


def test_delete_refuses_folder_still_being_copied(monkeypatch, qtbot, tmp_path: Path) -> None:
    """コピー中のフォルダは、削除確認を出す前に断る。"""
    from omnidesk.ui.path_reservations import RESERVATIONS

    copying = tmp_path / "album - Copy 1"
    copying.mkdir()
    infos: list[str] = []
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    monkeypatch.setattr(tab, "_selected_paths", lambda: [copying])

    def unexpected_question(*_args, **_kwargs):
        raise AssertionError("削除確認を出してはいけない")

    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.question",
        unexpected_question,
    )
    monkeypatch.setattr(
        "omnidesk.ui.file_browser.operations_controller.QMessageBox.information",
        lambda _parent, _title, message: infos.append(message),
    )

    with RESERVATIONS.reserve(writes=[copying]):
        tab._delete_selected()

    assert len(infos) == 1
    assert copying.name in infos[0]
    assert tab._file_operation_jobs == []
    assert copying.exists()


def test_inserted_folder_does_not_paint_partial_layout(qtbot, tmp_path: Path) -> None:
    """行が増えたときも、丸められた途中の位置（先頭付近）を描画しない。

    貼り付けたフォルダはコピーの完了より先に一覧へ現れる。その再レイアウトを
    保留していなかったため、先頭付近の画面がしばらく見えていた。
    """
    for number in range(400):
        (tmp_path / f"folder{number:03d}").mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    tab.resize(800, 600)
    tab.show()
    qtbot.waitExposed(tab)
    tab.navigate_to(tmp_path)
    _wait_for_directory_load(qtbot, tab, tmp_path)
    view = tab._tile_view
    view.setBatchSize(16)
    assert tab._select_path(tmp_path / "folder200", QAbstractItemView.ScrollHint.PositionAtCenter)
    qtbot.wait(800)
    bar = view.verticalScrollBar()
    assert bar is not None
    before = bar.value()
    assert before > 0
    painted_positions: list[int] = []

    class PaintObserver(QObject):
        def eventFilter(self, watched, event) -> bool:  # noqa: N802
            if event.type() == QEvent.Type.Paint and not view._layout_update_guard.active:
                painted_positions.append(bar.value())
            return False

    observer = PaintObserver(view)
    view.viewport().installEventFilter(observer)
    (tmp_path / "folder200 - Copy 1").mkdir()
    _wait_for_directory_load(qtbot, tab, tmp_path)
    qtbot.waitUntil(lambda: not view._layout_update_guard.active, timeout=3000)
    qtbot.wait(300)

    assert abs(bar.value() - before) <= 2
    assert all(abs(value - before) <= 2 for value in painted_positions), painted_positions
    _quiesce(qtbot, tab)
