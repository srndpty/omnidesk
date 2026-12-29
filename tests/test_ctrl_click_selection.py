"""自動選択やキー操作のあとの Ctrl+クリックで、選択が欠けないことのテスト。"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMenu

from omnidesk.ui.file_browser_tab import FileBrowserTab


@pytest.fixture(params=["list", "tile"])
def tab(request, qtbot, tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    for name in "abc":
        (folder / f"{name}.txt").touch()
    widget = FileBrowserTab()
    qtbot.addWidget(widget)
    widget.resize(900, 700)
    widget.show()
    qtbot.waitExposed(widget)
    widget.navigate_to(tmp_path)
    qtbot.waitUntil(lambda: widget._model.rowCount() == 1)
    if (widget._active_view() is widget._tile_view) != (request.param == "tile"):
        widget._handle_view_toggle_clicked()
    # 表示形式を決めてから入り、先頭の自動選択を実際の経路で起こす。
    widget.navigate_to(folder)
    qtbot.waitUntil(lambda: widget._model.rowCount() == 3)
    qtbot.waitUntil(lambda: selected_names(widget) == ["a.txt"])
    return widget


def selected_names(tab):
    return sorted(path.name for path in tab._selected_paths())


def ctrl_click(qtbot, tab, row):
    view = tab._active_view()
    qtbot.mouseClick(
        view.viewport(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.ControlModifier,
        view.visualRect(tab._model.index(row, 0)).center(),
    )


def select_by_open(qtbot, tab):
    pass


def select_by_edge_key(qtbot, tab):
    qtbot.keyClick(tab._active_view(), Qt.Key.Key_End)
    qtbot.keyClick(tab._active_view(), Qt.Key.Key_Home)


def select_by_arrow_key(qtbot, tab):
    view = tab._active_view()
    tile = view is tab._tile_view
    qtbot.keyClick(view, Qt.Key.Key_Right if tile else Qt.Key.Key_Down)
    qtbot.keyClick(view, Qt.Key.Key_Left if tile else Qt.Key.Key_Up)


def select_by_path(qtbot, tab):
    assert tab._select_path(tab.current_path() / "a.txt")


def select_by_context_menu(qtbot, tab):
    view = tab._active_view()
    view.clearSelection()
    tab._show_context_menu(view, view.visualRect(tab._model.index(0, 0)).center())


@pytest.mark.parametrize(
    "select_first",
    [
        select_by_open,
        select_by_edge_key,
        select_by_arrow_key,
        select_by_path,
        select_by_context_menu,
    ],
)
def test_ctrl_click_after_programmatic_selection(qtbot, monkeypatch, tab, select_first):
    monkeypatch.setattr(QMenu, "exec", lambda *_: None)
    select_first(qtbot, tab)
    assert selected_names(tab) == ["a.txt"]

    # 追加: 元の項目も操作対象に残る。
    ctrl_click(qtbot, tab, 1)
    assert selected_names(tab) == ["a.txt", "b.txt"]

    # 解除: 元の項目が、列の一部だけ選ばれた状態で残らない。
    ctrl_click(qtbot, tab, 0)
    assert selected_names(tab) == ["b.txt"]
    rows = {index.row() for index in tab._active_view().selectionModel().selectedIndexes()}
    assert rows == {1}
