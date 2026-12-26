"""表紙辞書、差分推論、フォルダ絞り込みの回帰テスト。"""

import gzip
import json
from threading import Event

import pytest

from omnidesk import tag_store, tagging
from omnidesk.cover_tags import Sources, build_dictionary
from omnidesk.ui.file_browser_tab import FileBrowserTab


@pytest.fixture
def sources(tmp_path):
    path = tmp_path / "tagger"
    csv = tmp_path / "old.csv"
    csv.write_text(
        'name,category,ips\nhero,4,"[""old""]"\nother_(work),4,"[""first"",""second""]"\n',
        encoding="utf8",
    )
    public = tmp_path / "public.gz"
    public.write_bytes(gzip.compress(b'{"hero":["series"]}'))
    data = Sources(path, csv, public)
    haruka, pixai = data.labels
    for label in data.labels:
        label.parent.mkdir(parents=True)
    haruka.write_text(
        json.dumps(
            {
                "tag_to_category": {
                    "hero": "character",
                    "other_(work)": "character",
                    "a_(dress)": "character",
                }
            }
        )
    )
    pixai.write_text(
        json.dumps(
            {
                "tags": ["x_(summer)_(work)", "work"],
                "tags_split": [["character", 1], ["copyright", 1]],
            }
        )
    )
    haruka.with_name("haruka-tagger.onnx").touch()
    pixai.with_name("model.onnx").touch()
    return data


def tags(*names):
    return [
        {"name": name, "category": "general" if name == "solo" else "character", "score": 0.88}
        for name in names
    ]


def test_dictionary_priority_and_refresh(tmp_path, sources):
    assert build_dictionary(sources) == {
        "hero": ("公開辞書", ["series"]),
        "other_(work)": ("PixAI CSV", ["first", "second"]),
        "x_(summer)_(work)": ("推定", ["work"]),
    }
    with tag_store.connect(tmp_path / "tags.db") as db:
        tag_store.refresh_dictionary(db, sources)
        for folder, names in [
            ("a", ["hero", "solo", "missing"]),
            ("b", ["missing"]),
            ("c", ["hero"]),
            ("d", []),
        ]:
            tag_store.save(db, tmp_path / folder, "v", "m", tags(*names))
        index = tag_store.read_index(db, tmp_path, set("abcd"))
        assert index.match([("copyright", "series"), ("general", "solo")]) == {"a"}
        assert index.match([], True) == {"b"}
        assert index.missing == {"missing": 2}
        assert "66.7%" in index.summary()
        assert "公開辞書" in tag_store.details(db, tmp_path / "a")
        sources.dictionary.write_bytes(gzip.compress(b'{"hero":["new"]}'))
        tag_store.refresh_dictionary(db, sources, True)
        updated = tag_store.read_index(db, tmp_path, {"a"})
        assert updated.match([("copyright", "new")]) == {"a"}
        assert not updated.match([("copyright", "series")])
        assert tag_store.current(db, tmp_path / "a", "v")


def test_cancel_resume_diff_and_failed_replacement(tmp_path, sources, mocker):
    folders = [tmp_path / "甲", tmp_path / "乙"]
    for folder in folders:
        folder.mkdir()
        (folder / "表紙.png").touch()
    db_path = tmp_path / "tags.db"
    cancel = Event()
    worker = mocker.patch("omnidesk.tagging.worker")
    predict = worker.return_value.__enter__.return_value

    def response(image):
        if image.parent == folders[1]:
            cancel.set()
        return {"model": "m", "tags": tags("hero")}

    predict.side_effect = response

    def run():
        return tagging.analyze(
            db_path, sources, folders, {".png"}, {".png"}, False, cancel, lambda msg: None
        )

    assert "中断" in run()
    cancel.clear()
    predict.side_effect = None
    predict.return_value = {"model": "m", "tags": []}
    assert "成功 1" in run()
    assert "省略 2" in run()
    assert worker.call_count == 2
    (folders[0] / "表紙.png").write_bytes(b"new")
    predict.return_value = {"error": True}
    assert "失敗 1" in run()
    with tag_store.connect(db_path) as db:
        assert "hero" in tag_store.details(db, folders[0])
    (folders[0] / "表紙.png").unlink()
    run()
    with tag_store.connect(db_path) as db:
        assert not tag_store.read_index(db, tmp_path, {"甲"}).folders


def test_panel_filters_only_current_tab(qtbot, tmp_path, sources):
    parent = tmp_path / "棚"
    folder = parent / "A"
    folder.mkdir(parents=True)
    (parent / "B").mkdir()
    (parent / "file.txt").touch()
    path = tmp_path / "tags.db"
    with tag_store.connect(path) as db:
        tag_store.refresh_dictionary(db, sources)
        tag_store.save(db, folder, "v", "m", tags("hero", "solo"))
        tag_store.save(db, parent / "B", "v", "m", tags("missing"))
    tabs = [FileBrowserTab(), FileBrowserTab()]
    for tab in tabs:
        qtbot.addWidget(tab)
        tab._tag_panel.path = path
        tab.navigate_to(parent)
    qtbot.waitUntil(lambda: all(t._model.rowCount() == 3 for t in tabs))
    tab = tabs[0]
    panel = tab._tag_panel
    tab._tag_button.click()
    qtbot.waitUntil(lambda: bool(panel.options))
    panel.edit.setText("series")
    panel.enter()
    assert tab._model.rowCount() == 1
    assert tabs[1]._model.rowCount() == 3
    assert tab._model.filePath(tab._model.index(0, 0)) == str(folder)
    panel.unmapped.setChecked(True)
    assert tab._model.rowCount() == 0
    panel.clear()
    assert tab._model.rowCount() == 3
    panel.unmapped.setChecked(True)
    assert tab._model.rowCount() == 1
    tab.navigate_to(folder)
    assert not panel.unmapped.isChecked()
    assert not panel.terms
    qtbot.waitUntil(lambda: panel.pending == 0)
    assert not panel.options


def test_panel_runs_diff_and_rebuilds_without_inference(qtbot, tmp_path, sources, mocker):
    parent = tmp_path / "棚"
    folder = parent / "表紙"
    folder.mkdir(parents=True)
    (folder / "001.jpg").touch()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    panel = tab._tag_panel
    panel.path = tmp_path / "tags.db"
    settings = panel.settings()
    settings.setValue("root", str(sources.root))
    settings.setValue("csv", str(sources.csv_path))
    settings.sync()
    tab.navigate_to(parent)
    qtbot.waitUntil(lambda: tab._model.rowCount() == 1)
    tab._tag_button.click()
    mocker.patch("omnidesk.ui.file_browser.tag_panel.Sources", return_value=sources)
    worker = mocker.patch("omnidesk.tagging.worker")
    worker.return_value.__enter__.return_value.return_value = {"model": "m", "tags": tags("hero")}
    panel.run_button.click()
    qtbot.waitUntil(lambda: not panel.pending)
    assert "成功 1" in panel.message.text()
    assert ("copyright", "series") in panel.index.tags
    sources.dictionary.write_bytes(gzip.compress(b'{"hero":["revised"]}'))
    panel.run_button.menu().actions()[3].trigger()
    qtbot.waitUntil(lambda: not panel.pending)
    assert ("copyright", "revised") in panel.index.tags
    assert worker.call_count == 1


def test_bundled_public_dictionary(tmp_path):
    with gzip.open(Sources(tmp_path, None).dictionary, "rt", encoding="utf8") as file:
        data = json.load(file)
    assert len(data) == 22017
    assert "touhou" in data["hakurei_reimu"]
