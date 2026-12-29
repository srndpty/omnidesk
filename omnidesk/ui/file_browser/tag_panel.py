"""タブ単位の表紙タグ検索とバックグラウンド処理の受け渡し。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from queue import SimpleQueue
from threading import Event
from weakref import WeakSet

from PyQt6 import sip
from PyQt6.QtCore import (
    QEvent,
    QRunnable,
    QSettings,
    QSignalBlocker,
    QStringListModel,
    Qt,
    QThreadPool,
    QTimer,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ... import tag_store, tagging
from ...cover_tags import Sources, database_path, default_csv
from ..media_icon_provider import MediaThumbnailProvider

logger = logging.getLogger(__name__)
CATEGORIES = {
    "": "すべて",
    "character": "キャラ",
    "copyright": "作品",
    "general": "一般",
    "artist": "作者",
    "meta": "メタ",
}


class Task(QRunnable):
    """Qt オブジェクトに触れず、終了後もキューだけに結果を返す。"""

    def __init__(self, queue, kind, generation, operation):
        super().__init__()
        self.queue, self.kind, self.generation, self.operation = queue, kind, generation, operation

    def run(self):
        error = ""
        result = None
        try:
            result = self.operation()
        except tagging.BusyError:
            error = "別のタブで処理中です。"
        except Exception:
            logger.exception("タグ処理に失敗しました: %s", self.kind)
            error = "タグ処理に失敗しました。設定とログを確認してください。"
        self.queue.put((self.kind, self.generation, result, error))


def query(path, operation):
    with tag_store.connect(path) as db:
        return operation(db)


def load_index(path, root, names, known, index):
    """DBも対象も前回から変わっていなければ、読み直さずに ``index`` を返す。

    数千フォルダの全タグを読むと数百msかかり、その間は画面の応答も鈍る。
    """
    source = (names, tag_store.stamp(path))
    if source == known:
        return source, index
    return source, query(path, lambda db: tag_store.read_index(db, root, names))


@dataclass
class FolderState:
    """フォルダごとに覚える検索条件と、読み込み済みの索引。"""

    terms: list[tuple[str, str]] = field(default_factory=list)
    unmapped: bool = False
    index: tag_store.Index = field(default_factory=tag_store.Index)
    source: tuple | None = None


def show_text(parent, title, content):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    text = QPlainTextEdit(dialog)
    text.setReadOnly(True)
    text.setPlainText(content)
    layout.addWidget(text)
    dialog.resize(520, 440)
    dialog.exec()
    dialog.deleteLater()


def configure(parent, settings):
    dialog = QDialog(parent)
    dialog.setWindowTitle("表紙タグの設定")
    layout = QVBoxLayout(dialog)
    layout.addWidget(
        QLabel("指定した環境の Python と推論コードを実行します。信頼できる場所を選んでください。")
    )

    def field(title, value, directory):
        layout.addWidget(QLabel(title))
        row = QHBoxLayout()
        edit = QLineEdit(value)
        row.addWidget(edit)
        browse = QPushButton("参照…")

        def choose():
            path = (
                QFileDialog.getExistingDirectory(dialog, title, edit.text())
                if directory
                else QFileDialog.getOpenFileName(dialog, title, edit.text(), "CSV (*.csv)")[0]
            )
            if path:
                edit.setText(path)

        browse.clicked.connect(choose)
        row.addWidget(browse)
        layout.addLayout(row)
        return edit

    root = field("Misskey Multiple Uploader の tagger フォルダ", settings.value("root", ""), True)
    csv = field(
        "旧 PixAI の selected_tags.csv（任意）",
        settings.value("csv", str(default_csv() or "")),
        False,
    )
    error = QLabel()
    layout.addWidget(error)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )

    def save():
        path = Path(root.text().strip())
        extra = csv.text().strip()
        if not path.is_absolute() or not all(
            (path / name).is_file()
            for name in (
                ".venv/Scripts/python.exe",
                "app/onnx_tagger.py",
                "../shared/local-api.json",
            )
        ):
            error.setText("仮想環境と app を含む tagger フォルダを指定してください。")
            return
        if extra and not Path(extra).is_file():
            error.setText("CSV を指定するか、空欄にしてください。")
            return
        settings.setValue("root", str(path))
        settings.setValue("csv", extra)
        settings.sync()
        dialog.accept()

    buttons.accepted.connect(save)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.resize(580, 220)
    accepted = dialog.exec()
    dialog.deleteLater()
    return accepted


class TagPanel(QWidget):
    _panels = WeakSet()
    # 索引は大きいので、直近のフォルダの分だけ持つ。検索条件はすべて覚えておく。
    CACHED_INDEXES = 3

    def __init__(self, tab):
        super().__init__(tab)
        self._panels.add(self)
        self.tab = tab
        self.path = database_path()
        self.root = tab.current_path()
        self.index = tag_store.Index()
        self.total = 0
        self.terms = []
        self._states: dict[Path, FolderState] = {}
        # index の読み込み元（対象フォルダ名の集合と、DBの印）。
        self._source: tuple | None = None
        self._loading: frozenset[str] | None = None
        self.queue = SimpleQueue()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.receive)
        self.pending = 0
        self.generation = 0
        self.detail_generation = 0
        self.cancel = Event()
        self.destroyed.connect(self.cancel.set)
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(0, 0, 8, 0)
        bar = QHBoxLayout()
        self.layout_box.addLayout(bar)
        self.run_button = QToolButton()
        self.run_button.setText("表紙をタグ付け")
        self.run_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.run_button.clicked.connect(lambda: self.start("diff"))
        menu = QMenu(self.run_button)
        for label, mode in [
            ("未解析・変更分", "diff"),
            ("選択フォルダを再解析", "selected"),
            ("全件再解析", "all"),
            ("作品辞書を再構築", "dictionary"),
        ]:
            menu.addAction(label, partial(self.start, mode))
        menu.addSeparator()
        menu.addAction("設定…", self.settings_dialog)
        self.run_button.setMenu(menu)
        bar.addWidget(self.run_button)
        self.stop = QPushButton("中断")
        self.stop.clicked.connect(self.cancel.set)
        self.stop.hide()
        bar.addWidget(self.stop)
        self.category = QComboBox()
        for key, label in CATEGORIES.items():
            self.category.addItem(label, key)
        bar.addWidget(self.category)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("タグを入力し候補を選択・複数指定で AND 検索")
        self.edit.setClearButtonEnabled(True)
        bar.addWidget(self.edit, 1)
        self.suggestions = QStringListModel(self)
        self.complete = QCompleter(self.suggestions, self)
        self.complete.setWidget(self.edit)
        self.complete.setFilterMode(Qt.MatchFlag.MatchContains)
        self.complete.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.complete.activated[str].connect(self.choose)
        # QCompleter 自身のフィルタより後に付け、Tab / Enter を先に受け取る。
        self.popup = self.complete.popup()
        self.popup.installEventFilter(self)
        self.edit.textEdited.connect(self.suggest)
        self.edit.returnPressed.connect(self.enter)
        browse = QToolButton()
        browse.setText("候補")
        browse.setToolTip("現在のカテゴリのタグを件数順に表示")
        browse.clicked.connect(lambda: self.suggest(self.edit.text()))
        bar.addWidget(browse)
        self.category.currentIndexChanged.connect(self.candidates)
        self.unmapped = QCheckBox("作品未対応")
        self.unmapped.toggled.connect(self.apply)
        bar.addWidget(self.unmapped)
        missing = QPushButton("未対応キャラ")
        missing.clicked.connect(self.show_missing)
        bar.addWidget(missing)
        clear = QPushButton("解除")
        clear.clicked.connect(self.clear)
        bar.addWidget(clear)
        self.chip_area = QScrollArea()
        self.chip_area.setWidgetResizable(True)
        self.chip_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.chip_area.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        self.chips = QHBoxLayout(container)
        self.chips.setContentsMargins(0, 0, 0, 0)
        self.chip_area.setWidget(container)
        self.chip_area.hide()
        self.layout_box.addWidget(self.chip_area)
        self.summary = QLabel()
        self.message = QLabel()
        for label in [self.summary, self.message]:
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.layout_box.addWidget(label)
        self.message.hide()
        self.options = {}
        self.hide()
        tab._source_model.directoryLoaded.connect(self.reload)

    def settings(self):
        return QSettings(str(self.path.with_name("tagging.ini")), QSettings.Format.IniFormat)

    def settings_dialog(self):
        configure(self, self.settings())

    def toggle(self, visible):
        self.setVisible(visible)
        if visible:
            self.reload()
            self.edit.setFocus()
        else:
            for state in self._states.values():
                state.terms, state.unmapped = [], False
            self.clear()

    def navigated(self):
        """移動先の条件へ切り替える。一覧の行が入れ替わる直前にタブから呼ばれる。"""
        if self.root == self.tab.current_path():
            return
        self._states[self.root] = FolderState(
            self.terms, self.unmapped.isChecked(), self.index, self._source
        )
        self.root = self.tab.current_path()
        state = self._states.pop(self.root, None) or FolderState()
        for old in list(self._states.values())[: -self.CACHED_INDEXES]:
            old.index, old.source = tag_store.Index(), None
        self.generation += 1
        self.detail_generation += 1
        self.cancel.set()
        self.index, self._source, self._loading = state.index, state.source, None
        self.total = len(state.source[0]) if state.source else 0
        self._restore_inputs(state.terms, state.unmapped)
        self.tab._model.stage_tag_names(self._show_filter())
        self.message.hide()

    def submit(self, kind, operation):
        self.pending += 1
        self.timer.start(60)
        generation = self.detail_generation if kind == "details" else self.generation
        QThreadPool.globalInstance().start(Task(self.queue, kind, generation, operation))

    def folders(self):
        return [e for e in self.tab._source_model.entries() if e.is_dir]

    def reload(self, *_, force=False):
        if self.isHidden():
            return
        names = frozenset(os.path.normcase(e.name) for e in self.folders())
        if names == self._loading and not force:
            # 開いた直後は走査が2回完了する。同じ対象を二重に読まない。
            return
        self.generation += 1
        self._loading = names
        self.total = len(names)
        known = None if force else self._source
        self.submit("index", partial(load_index, self.path, self.root, names, known, self.index))

    def notify(self, message):
        self.message.setText(message)
        self.message.setToolTip(message)
        self.message.show()

    def receive(self):
        while not self.queue.empty():
            kind, generation, value, error = self.queue.get()
            if kind == "progress":
                if generation == self.root:
                    self.notify(value)
                continue
            self.pending -= 1
            if kind == "run":
                self.run_button.show()
                self.stop.hide()
                if self.root == self.run_root:
                    self.notify(error or value)
                for panel in list(self._panels):
                    if not sip.isdeleted(panel) and panel.path == self.path:
                        panel.reload(force=True)
            elif generation == (self.detail_generation if kind == "details" else self.generation):
                if kind == "index":
                    self._loading = None
                if error:
                    if kind == "details":
                        show_text(self, "表紙のタグ", error)
                    else:
                        self.notify(error)
                elif kind == "index":
                    self._source, index = value
                    if index is not self.index:
                        self.index = index
                        self.candidates()
                        self.apply()
                else:
                    show_text(self, "表紙のタグ", value)
        if not self.pending:
            self.timer.stop()

    def start(self, mode, *_):
        settings = self.settings()
        if not settings.value("root") and not configure(self, settings):
            return
        csv = settings.value("csv", str(default_csv() or ""))
        sources = Sources(Path(settings.value("root")), Path(csv) if csv else None)
        folders = []
        if mode != "dictionary":
            folders = [Path(e.path) for e in self.folders()]
            if mode == "selected":
                selection = set(self.tab._selected_paths())
                folders = [p for p in folders if p in selection]
            if not folders:
                self.notify("対象のフォルダがありません。")
                return
        self.cancel.clear()
        self.run_button.hide()
        self.stop.show()
        self.notify("準備中…")
        images = MediaThumbnailProvider.IMAGE_EXTENSIONS
        queue, root = self.queue, self.root
        self.run_root = root
        self.submit(
            "run",
            partial(
                tagging.analyze,
                self.path,
                sources,
                folders,
                images,
                images | MediaThumbnailProvider.VIDEO_EXTENSIONS,
                mode != "diff",
                self.cancel,
                lambda msg: queue.put(("progress", root, msg, "")),
            ),
        )

    def details(self, path):
        self.detail_generation += 1
        self.submit("details", partial(query, self.path, lambda db: tag_store.details(db, path)))

    def show_missing(self):
        lines = [f"{count} 件　{name}" for name, count in self.index.missing.most_common()]
        show_text(
            self,
            "未対応キャラクター（フォルダ数順）",
            "\n".join(lines) or "未対応のキャラクターはありません。",
        )

    def candidates(self, *_):
        category = self.category.currentData()
        self.options = {
            f"{tag}   [{CATEGORIES.get(kind, kind)}・{len(names)}件]": (kind, tag)
            for (kind, tag), names in sorted(
                self.index.tags.items(), key=lambda item: -len(item[1])
            )
            if (not category or category == kind) and (kind, tag) not in self.terms
        }
        self.suggestions.setStringList(list(self.options))
        if self.popup.isVisible():
            self._highlight(self.edit.text())

    def suggest(self, text):
        self.edit.setFocus()
        self.complete.setCompletionPrefix(text)
        self.complete.complete()
        self._highlight(text)

    def _highlight(self, text):
        """確定される候補を選んでおく。完全一致があれば優先し、なければ先頭にする。

        未入力のときは、Enter で意図しないタグが入らないよう何も選ばない。
        """
        text = text.strip().casefold()
        model = self.complete.completionModel()
        if not text or model is None or not model.rowCount():
            return
        first = model.index(0, 0)
        exact = next((k for k, (_, tag) in self.options.items() if tag.casefold() == text), None)
        found = (
            model.match(first, Qt.ItemDataRole.DisplayRole, exact, 1, Qt.MatchFlag.MatchExactly)
            if exact
            else []
        )
        self.popup.setCurrentIndex(found[0] if found else first)

    def eventFilter(self, watched, event):  # noqa: N802
        """候補の一覧が開いている間、Tab / Enter で選択中の候補を確定する。"""
        if (
            watched is self.popup
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and self.popup.currentIndex().isValid()
        ):
            label = self.popup.currentIndex().data()
            self.popup.hide()
            self.choose(label)
            return True
        return super().eventFilter(watched, event)

    def enter(self):
        text = self.edit.text().strip().casefold()
        for label, (_, tag) in self.options.items():
            if tag.casefold() == text:
                self.choose(label)
                break

    def choose(self, label):
        if label in self.options:
            self.terms.append(self.options[label])
            self.edit.clear()
            self.apply()
            self.candidates()

    def remove(self, term, *_):
        self.terms.remove(term)
        self.candidates()
        self.apply()

    def clear(self):
        self._set_filter([], False)

    def _set_filter(self, terms, unmapped):
        self._restore_inputs(terms, unmapped)
        self.apply()

    def _restore_inputs(self, terms, unmapped):
        self.edit.clear()
        self.terms = terms
        with QSignalBlocker(self.unmapped):
            self.unmapped.setChecked(unmapped)
        self.candidates()

    def apply(self, *_):
        self.tab._apply_tag_filter(self._show_filter())

    def _show_filter(self):
        """選択中のタグと集計を表示し、条件に合うフォルダ名を返す。"""
        while self.chips.count():
            item = self.chips.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        chip_height = 0
        for term in self.terms:
            chip = QPushButton(term[1] + "  ×")
            chip.setToolTip(term[1])
            chip.clicked.connect(partial(self.remove, term))
            self.chips.addWidget(chip)
            # テーマの余白を反映させてから高さを測る。
            chip.ensurePolished()
            chip_height = max(chip_height, chip.sizeHint().height())
        self.chips.addStretch()
        self.chip_area.setVisible(bool(self.terms))
        if self.terms:
            scroll_bar = self.chip_area.horizontalScrollBar()
            assert scroll_bar is not None
            self.chip_area.setFixedHeight(chip_height + scroll_bar.sizeHint().height())
        names = self.index.match(self.terms, self.unmapped.isChecked())
        count = f"{len(names)} / {self.total}件　" if names is not None else ""
        self.summary.setText(count + self.index.summary())
        self.summary.setToolTip(self.summary.text())
        return names
