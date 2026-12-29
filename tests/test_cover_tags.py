"""表紙辞書、差分推論、フォルダ絞り込みの回帰テスト。"""

import gzip
import json
import os
import sqlite3
from threading import Event

import pytest
from PyQt6.QtCore import Qt

from omnidesk import tag_store, tagging
from omnidesk.cover_tags import Sources, build_dictionary, signature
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
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared/danbooru-categories.json").write_text("{}")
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
        assert "旧結果" in tag_store.details(db, folders[0])
        index = tag_store.read_index(db, tmp_path, {"甲", "乙"})
        assert index.folders == {"乙"}
        assert not index.tags and not index.detected and not index.mapped
    predict.return_value = {"model": "m", "tags": tags("solo")}
    assert "成功 1" in run()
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


@pytest.mark.parametrize("return_method", ["go_back", "go_up"])
def test_panel_restores_folder_filter(qtbot, tmp_path, return_method):
    parent = tmp_path / "棚"
    folder = parent / "A"
    folder.mkdir(parents=True)
    (folder / "cover.jpg").touch()
    (parent / "B").mkdir()
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    panel = tab._tag_panel
    panel.path = tmp_path / "tags.db"
    with tag_store.connect(panel.path) as db:
        tag_store.save(db, folder, "v", "m", tags("missing", "solo"))
        tag_store.save(db, parent / "B", "v", "m", tags("missing"))
    tab.navigate_to(parent)
    tab._tag_button.click()
    qtbot.waitUntil(lambda: bool(panel.options))
    for tag in ("missing", "solo"):
        panel.edit.setText(tag)
        panel.enter()
    panel.unmapped.setChecked(True)
    assert len(panel.terms) == 2
    assert tab._model.rowCount() == 1

    tab.navigate_to(folder)
    assert not panel.terms and not panel.unmapped.isChecked()
    qtbot.waitUntil(lambda: tab._model.rowCount() == 1)
    getattr(tab, return_method)()
    qtbot.waitUntil(lambda: panel.pending == 0)
    assert [tag for _, tag in panel.terms] == ["missing", "solo"]
    assert panel.unmapped.isChecked()
    assert tab._model.rowCount() == 1
    assert tab._model.filePath(tab._model.index(0, 0)) == str(folder)

    panel.clear()
    tab.navigate_to(folder)
    tab.go_up()
    qtbot.waitUntil(lambda: panel.pending == 0 and tab._model.rowCount() == 2)
    assert not panel.terms and not panel.unmapped.isChecked()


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


def test_inference_version_tracks_code_and_categories_only(sources, mocker):
    worker = sources.root / "app/nested/worker.py"
    worker.parent.mkdir(parents=True)
    worker.write_text("v1")
    script = sources.root / "worker.py"
    script.write_text("v1")
    mocker.patch("omnidesk.cover_tags.resource_path", return_value=script)
    before = sources.inference_version()
    sources.dictionary.write_bytes(b"changed")
    sources.csv_path.write_text("new")
    (sources.root.parent / "shared/local-api.json").write_text("{}")
    assert sources.inference_version() == before
    for path in (worker, script, sources.root.parent / "shared/danbooru-categories.json"):
        path.write_text("changed")
        after = sources.inference_version()
        assert after != before
        before = after


@pytest.mark.parametrize(
    "change",
    ["replace", "replace_cancel", "remove", "priority", "cancel", "error", "same", "crash"],
)
def test_verify_cover_before_saving(tmp_path, mocker, change):
    folder = tmp_path / "a"
    folder.mkdir()
    cover = folder / "a.png"
    cover.write_bytes(b"abc")
    cancel = Event()
    with tag_store.connect(tmp_path / "db") as db:

        def run(predict, force=True):
            return tagging.scan(
                db, [folder], "v", {".png"}, {".png"}, force, cancel, lambda msg: None, predict
            )

        assert "成功 1" in run(lambda _: {"model": "m", "tags": tags("hero")})

        def predict(image):
            if change == "crash":
                image.write_bytes(b"changed")
                raise BrokenPipeError
            if change in {"replace", "replace_cancel"}:
                info = image.stat()
                other = folder / "replacement"
                other.write_bytes(b"def")
                os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
                other.replace(image)
                if change == "replace_cancel":
                    cancel.set()
            elif change == "remove":
                image.unlink()
            elif change == "priority":
                other = folder / "0.png"
                other.touch()
                mocker.patch.object(tagging, "first_media", return_value=other)
            elif change == "cancel":
                cancel.set()
            elif change == "error":
                mocker.patch.object(tagging, "first_media", side_effect=OSError)
            else:
                return {"error": True}
            return {"model": "m", "tags": tags("solo")}

        if change == "crash":
            with pytest.raises(BrokenPipeError):
                run(predict)
            assert not tag_store.read_index(db, tmp_path, {"a"}).folders
            return
        result = run(predict)
        assert "成功 0" in result
        index = tag_store.read_index(db, tmp_path, {"a"})
        assert ("general", "solo") not in index.tags
        if change == "replace_cancel":
            assert "中断" in result
            assert not index.folders and not index.tags
            assert "旧結果" in tag_store.details(db, folder)
            cancel.clear()
            assert "成功 1" in run(lambda _: {"model": "m", "tags": tags("solo")}, force=False)
            assert "旧結果" not in tag_store.details(db, folder)
        if change in {"replace", "remove", "priority"}:
            assert not index.folders
        if change in {"same", "cancel"}:
            assert index.detected == {"a"}
            assert "旧結果" not in tag_store.details(db, folder)


def test_details_survive_other_tab_refresh_but_not_navigation(qtbot, tmp_path, mocker):
    first, second = FileBrowserTab(), FileBrowserTab()
    for tab in (first, second):
        qtbot.addWidget(tab)
        tab._tag_panel.path = tmp_path / "db"
    panel = first._tag_panel
    panel.show()
    jobs = []
    mocker.patch(
        "omnidesk.ui.file_browser.tag_panel.QThreadPool.globalInstance"
    ).return_value.start.side_effect = jobs.append
    show = mocker.patch("omnidesk.ui.file_browser.tag_panel.show_text")
    panel.details(tmp_path)
    other = second._tag_panel
    other.run_root = other.root
    other.pending = 1
    other.queue.put(("run", 0, "完了", ""))
    other.receive()
    assert len(jobs) == 2
    jobs[0].run()
    panel.receive()
    show.assert_called_once()
    panel.details(tmp_path)
    old = jobs[-1]
    first.navigate_to(tmp_path)
    old.run()
    panel.receive()
    show.assert_called_once()


def test_many_tags_do_not_raise_minimum_width(qtbot):
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    panel = tab._tag_panel
    panel.show()
    tab.show()
    qtbot.waitExposed(tab)
    before = tab.minimumSizeHint().width()
    panel.terms = [("general", f"very_long_tag_name_{i}") for i in range(30)]
    panel.apply()
    qtbot.wait(50)
    assert tab.minimumSizeHint().width() <= before + 20
    assert panel.chip_area.horizontalScrollBar().maximum() > 0


def test_existing_database_preserves_same_cover_and_retries_stale(tmp_path):
    path = tmp_path / "legacy.db"
    folder = tmp_path / "a"
    folder.mkdir()
    image = folder / "cover.png"
    image.touch()
    old = "old" + signature([image])
    # 旧形式のテーブルと指紋をそのまま用意する。
    db = sqlite3.connect(path)
    with db:
        db.execute(
            "CREATE TABLE folders(parent TEXT,name TEXT,fingerprint TEXT,model TEXT,PRIMARY KEY(parent,name))"
        )
        db.execute("INSERT INTO folders VALUES(?,?,?,?)", (*tag_store.key(folder), old, "old"))
    db.close()
    with tag_store.connect(path) as db:
        assert tag_store.current(db, folder, old)

        def run(db, response):
            return tagging.scan(
                db,
                [folder],
                "new",
                {".png"},
                {".png"},
                False,
                Event(),
                lambda _: None,
                lambda _: response,
            )

        assert "失敗 1" in run(db, {"error": True})
        assert tag_store.current(db, folder, old)
        image.write_bytes(b"changed")
        assert "失敗 1" in run(db, {"error": True})
        assert not tag_store.current(db, folder, old)
    with tag_store.connect(path) as db:
        assert not tag_store.read_index(db, tmp_path, {"a"}).folders
        assert "成功 1" in run(db, {"model": "m", "tags": tags("hero")})
        assert tag_store.read_index(db, tmp_path, {"a"}).detected == {"a"}
        assert "省略 1" in run(db, {"error": True})


@pytest.fixture
def suggesting_panel(qtbot):
    tab = FileBrowserTab()
    qtbot.addWidget(tab)
    panel = tab._tag_panel
    tab.show()
    qtbot.waitExposed(tab)
    tab._tag_button.click()
    panel.index = tag_store.Index(
        tags={
            ("general", "black_hair"): {"a", "b", "c"},
            ("general", "black_skirt"): {"a", "b"},
            ("general", "black"): {"a"},
        }
    )
    panel.candidates()
    yield panel
    panel.popup.hide()


@pytest.mark.parametrize("key", [Qt.Key.Key_Tab, Qt.Key.Key_Return, Qt.Key.Key_Enter])
@pytest.mark.parametrize(
    ("text", "moves", "expected"),
    [("bla", 0, "black_hair"), ("bla", 1, "black_skirt"), ("black", 0, "black")],
)
def test_completion_key_chooses_highlighted_tag(
    qtbot, suggesting_panel, key, text, moves, expected
):
    panel = suggesting_panel
    qtbot.keyClicks(panel.edit, text)
    assert panel.popup.isVisible()
    for _ in range(moves):
        qtbot.keyClick(panel.popup, Qt.Key.Key_Down)
    qtbot.keyClick(panel.popup, key)
    assert panel.terms == [("general", expected)]
    assert not panel.edit.text()
    assert not panel.popup.isVisible()


def test_browsing_all_candidates_selects_nothing(qtbot, suggesting_panel):
    panel = suggesting_panel
    panel.suggest("")
    assert panel.popup.isVisible()
    qtbot.keyClick(panel.popup, Qt.Key.Key_Return)
    assert not panel.terms


def test_long_tag_is_not_truncated(qtbot, suggesting_panel):
    panel = suggesting_panel
    panel.terms = [("copyright", "ano_hi_mita_hana_no_namae_wo_bokutachi_wa_mada_shiranai.")]
    panel.apply()
    qtbot.wait(50)
    chip = panel.chips.itemAt(0).widget()
    assert chip.width() >= chip.sizeHint().width()
    assert chip.fontMetrics().horizontalAdvance(chip.text()) < chip.width()
