"""フォルダを戻ったときの即時表示・位置復元・先頭選択のテスト。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import QItemSelectionModel

from omnidesk import tag_store
from omnidesk.ui.directory_model import DirectoryModel
from omnidesk.ui.file_browser_tab import FileBrowserTab

FOLDER_COUNT = 400


@pytest.fixture
def shelf(tmp_path):
    root = tmp_path / "棚"
    for number in range(FOLDER_COUNT):
        (root / f"{number:03d}").mkdir(parents=True)
    for number in (300, 301):
        for name in ("a.txt", "b.txt"):
            (root / f"{number:03d}" / name).touch()
    return root


@pytest.fixture
def tab(qtbot, tmp_path, shelf):
    widget = FileBrowserTab()
    qtbot.addWidget(widget)
    widget._tag_panel.path = tmp_path / "tags.db"
    widget.resize(900, 700)
    widget.show()
    qtbot.waitExposed(widget)
    widget.navigate_to(shelf)
    qtbot.waitUntil(lambda: widget._model.rowCount() == FOLDER_COUNT)
    return widget


def scroll_bar(tab):
    return tab._active_view().verticalScrollBar()


def current_name(tab):
    return Path(tab._model.filePath(tab._active_view().currentIndex())).name


def open_folder(qtbot, tab, name, offset=40):
    """深い位置までスクロールしてからフォルダを開き、離れる前の位置を返す。"""
    folder = tab.current_path() / name
    assert tab._select_path(folder, tab._tile_view.ScrollHint.PositionAtCenter)
    qtbot.wait(700)
    scroll_bar(tab).setValue(scroll_bar(tab).value() + offset)
    position = scroll_bar(tab).value()
    tab._handle_index_activated(tab._active_view().currentIndex())
    qtbot.waitUntil(lambda: tab._model.rowCount() == 2)
    return position


@pytest.mark.parametrize("return_method", ["go_back", "go_up"])
@pytest.mark.parametrize("tile", [True, False])
def test_return_restores_rows_and_scroll_immediately(qtbot, tab, return_method, tile):
    if not tile:
        tab._handle_view_toggle_clicked()
    position = open_folder(qtbot, tab, "300", offset=40 if tile else 3)
    assert position > 0

    getattr(tab, return_method)()

    # 走査の完了を待たずに、行・位置・選択が揃っている。
    assert tab._model.rowCount() == FOLDER_COUNT
    assert scroll_bar(tab).value() == position
    assert current_name(tab) == "300"
    qtbot.wait(700)
    assert scroll_bar(tab).value() == position
    assert current_name(tab) == "300"


def test_return_with_filter_restores_position_and_reuses_index(qtbot, tab, shelf, mocker):
    panel = tab._tag_panel
    with tag_store.connect(panel.path) as db:
        for number in range(100, FOLDER_COUNT):
            tag_store.save(
                db,
                shelf / f"{number:03d}",
                "v",
                "m",
                [{"name": "solo", "category": "general", "score": 0.9}],
            )
    tab._tag_button.click()
    qtbot.waitUntil(lambda: bool(panel.options))
    panel.edit.setText("solo")
    panel.enter()
    assert tab._model.rowCount() == FOLDER_COUNT - 100

    position = open_folder(qtbot, tab, "300")
    # 絞り込んだ状態から入っても、先頭が選択され一覧が操作対象になる。
    qtbot.waitUntil(lambda: current_name(tab) == "a.txt")
    qtbot.waitUntil(lambda: panel.pending == 0)
    read_index = mocker.spy(tag_store, "read_index")

    tab.go_back()

    assert tab._model.rowCount() == FOLDER_COUNT - 100
    assert scroll_bar(tab).value() == position
    assert current_name(tab) == "300"
    qtbot.wait(700)
    qtbot.waitUntil(lambda: panel.pending == 0)
    assert scroll_bar(tab).value() == position
    read_index.assert_not_called()


@pytest.mark.parametrize("tile", [True, False])
@pytest.mark.parametrize("stale_pending", [True, False])
def test_tag_filter_change_keeps_matching_multi_selection(qtbot, tab, shelf, tile, stale_pending):
    if not tile:
        tab._handle_view_toggle_clicked()
    view = tab._active_view()
    flags = QItemSelectionModel.SelectionFlag
    flag = flags.Select if tile else flags.Select | flags.Rows
    view.selectionModel().clear()
    for name in ("200", "201", "205", "300"):
        view.selectionModel().setCurrentIndex(tab._model.index(str(shelf / name)), flag)
    if stale_pending:
        tab._pending_selection_path = shelf / "210"

    def selected_names():
        return sorted(path.name for path in tab._selected_paths())

    # 絞り込みの追加: 全件が残る。中央寄せの再試行が終わっても1件に戻らない。
    tab._apply_tag_filter({f"{number:03d}" for number in range(100, FOLDER_COUNT)})
    assert selected_names() == ["200", "201", "205", "300"]
    assert current_name(tab) == "300"
    qtbot.wait(900)
    assert selected_names() == ["200", "201", "205", "300"]

    # 現在項目だけが外れる: 残りの選択は保ち、その先頭を現在項目にする。
    tab._apply_tag_filter({f"{number:03d}" for number in range(100, 300)})
    assert selected_names() == ["200", "201", "205"]
    assert current_name(tab) == "200"

    # 絞り込みの解除でも保つ。
    tab._apply_tag_filter(None)
    qtbot.wait(900)
    assert selected_names() == ["200", "201", "205"]

    # 選択が1件も残らなければ先頭を選ぶ。
    tab._apply_tag_filter({"010", "011"})
    assert selected_names() == ["010"]


def test_unselectable_pending_path_does_not_block_first_row(qtbot, tab, shelf):
    # 絞り込みで選べなかった選択待ちが残っている状況。
    tab._pending_selection_path = shelf / "301"
    tab.navigate_to(shelf / "300")
    qtbot.waitUntil(lambda: current_name(tab) == "a.txt")


def test_changes_made_while_away_are_applied_after_return(qtbot, tab, shelf):
    open_folder(qtbot, tab, "300")
    (shelf / "000").rmdir()
    (shelf / "new").mkdir()
    tab.go_back()

    def names():
        return {entry.name for entry in tab._source_model.entries()}

    qtbot.waitUntil(lambda: "new" in names() and "000" not in names())


def test_snapshot_is_not_used_after_hidden_setting_changes(qtbot, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "a").touch()
    model = DirectoryModel()
    with qtbot.waitSignal(model.directoryLoaded):
        model.setRootPath(str(first))
    with qtbot.waitSignal(model.directoryLoaded):
        model.setRootPath(str(second))
    model.set_show_hidden(False)
    with qtbot.waitSignal(model.directoryLoaded):
        model.setRootPath(str(first))
        assert model.rowCount() == 0
    assert model.rowCount() == 1


def test_tag_chips_are_fully_visible(qtbot, tab):
    panel = tab._tag_panel
    tab._tag_button.click()
    panel.terms = [("general", f"long_tag_name_{number}") for number in range(20)]
    panel.apply()
    qtbot.wait(50)
    chip = panel.chips.itemAt(0).widget()
    viewport = panel.chip_area.viewport()
    # 横スクロールバーが出ていても、上下が欠けない。
    assert panel.chip_area.horizontalScrollBar().maximum() > 0
    assert chip.height() >= chip.sizeHint().height()
    assert chip.mapTo(viewport, chip.rect().topLeft()).y() >= 0
    assert chip.mapTo(viewport, chip.rect().bottomLeft()).y() < viewport.height()
