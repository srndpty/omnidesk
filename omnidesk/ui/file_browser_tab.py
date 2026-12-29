"""File browser widget that powers each tab."""

from __future__ import annotations

import logging
from pathlib import Path

from PyQt6.QtCore import QItemSelectionModel, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLineEdit,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..theme import FILE_BROWSER_VIEW_OBJECT_NAME
from .file_browser.actions import FileBrowserActionsMixin
from .file_browser.address_bar_controller import AddressBarController
from .file_browser.clipboard import ClipboardController, FileBrowserClipboardMixin
from .file_browser.command_runner import FileBrowserCommandRunnerMixin
from .file_browser.navigation_controller import FileBrowserNavigationMixin
from .file_browser.operations_controller import FileBrowserOperationsMixin
from .file_browser.selection_restore_controller import SelectionRestoreController
from .file_browser.settled_scroll_controller import SettledScrollController
from .file_browser.sort_model import SortedFileSystemModel
from .file_browser.sort_refresh_controller import SortRefreshController
from .file_browser.status_controller import BrowserStatusController, FileBrowserStatusMixin
from .file_browser.tag_panel import TagPanel
from .file_browser.thumbnail_controller import FileBrowserThumbnailMixin
from .file_browser.toolbar import _configure_arrow_button
from .file_browser.view_mode_controller import ViewModeController
from .file_browser.views import (
    _FileTileView,
    _FileTreeView,
    navigation_cursor_action,
    navigation_edge_row,
    navigation_event_without_control,
)
from .file_browser_background import FileBrowserThumbnailScheduler
from .file_browser_navigation import DirectoryFingerprint, ViewPosition
from .file_operation_jobs import FileOperationJob, FileOperationSignals
from .media_file_system_model import MediaFileSystemModel
from .qt_lifetime import own_by_application

logger = logging.getLogger(__name__)

# 明示的な再読込の完了通知が届かなかった場合に、保留を打ち切るまでの猶予。
# 打ち切るだけで仕上げはしないので、遅いドライブで長引いても実害はない。
DEFERRED_REFRESH_FALLBACK_MS = 30_000

__all__ = [
    "FileBrowserTab",
    "navigation_cursor_action",
    "navigation_edge_row",
    "navigation_event_without_control",
]


class FileBrowserTab(
    FileBrowserActionsMixin,
    FileBrowserClipboardMixin,
    FileBrowserCommandRunnerMixin,
    FileBrowserNavigationMixin,
    FileBrowserOperationsMixin,
    FileBrowserStatusMixin,
    FileBrowserThumbnailMixin,
    QWidget,
):
    """走査ベースのディレクトリモデルを使うファイルブラウザのタブ。"""

    DEFAULT_NAME_COLUMN_WIDTH = 420
    MEDIA_RATIO_THRESHOLD = 0.6
    MEDIA_MIN_COUNT = 4
    MEDIA_SCAN_LIMIT = 60

    directoryChanged = pyqtSignal(Path)
    requestOpenInNewTab = pyqtSignal(Path)
    nameColumnWidthChanged = pyqtSignal(int)
    statusChanged = pyqtSignal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        name_column_width: int | None = None,
        show_hidden: bool = True,
    ) -> None:
        QWidget.__init__(self, parent)
        self._current_path = Path.home()
        self._navigation_history: list[Path] = []
        self._forward_history: list[Path] = []
        self._has_loaded_root = False
        self._view_positions: dict[str, ViewPosition] = {}
        self._pending_view_position: ViewPosition | None = None
        self._current_directory_fingerprint: DirectoryFingerprint | None = None
        self._current_directory_has_local_changes = False
        self._is_active = False
        self._deferred_refresh_target: Path | None = None
        self._preserve_selection_on_refresh = True
        self._settled_scroll_controller = SettledScrollController(
            self,
            select_path=lambda path, hint, defer_settle: self._select_path(
                path,
                hint,
                defer_settle=defer_settle,
            ),
            selected_path=lambda: self._selected_index_path(),
        )

        # 走査ベースのモデル。``.``/``..`` は os.scandir が返さないので setFilter は不要。
        # シンボリックリンクの扱い（種別は辿る／メタdataは辿らない）はモデル側の
        # DirectoryScanJob._build_entry に集約してある。書き込みAPIも実装していない。
        self._source_model = MediaFileSystemModel(self)

        # 名前順/拡張子順の並べ替えはプロキシ側で制御し、UI からは従来どおり
        # ``self._model`` を QFileSystemModel と同じ感覚で扱えるようにする。
        self._model = SortedFileSystemModel(self)
        self._model.setSourceModel(self._source_model)

        # 並べ替えや行の増減で可視項目が入れ替わったら、サムネイル要求を再評価する。
        self._model.layoutChanged.connect(self._on_layout_changed)
        self._model.rowsInserted.connect(self._on_rows_inserted)
        self._model.rowsRemoved.connect(self._on_rows_removed)
        self._tree_view = _FileTreeView(self)
        self._tree_view.setModel(self._model)
        self._tree_view.setAlternatingRowColors(True)
        self._tree_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tree_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        # ``activated`` はダブルクリックとEnterの両方で出る。``doubleClicked`` も
        # つなぐと1回のダブルクリックでハンドラが2回走り、2回目は最初の遷移で
        # 作り直された行に対する古いインデックスを受け取る。空パスを開こうとして
        # カレントディレクトリ（インストール先）がエクスプローラーで開いていた。
        self._tree_view.activated.connect(self._handle_index_activated)
        self._tree_view.setRootIsDecorated(False)
        self._tree_view.setUniformRowHeights(True)
        self._tree_view.setIconSize(QSize(32, 32))

        header = self._tree_view.header()
        assert header is not None
        header.setStretchLastSection(False)
        header.setSectionsClickable(True)
        header.setMinimumSectionSize(80)
        header.sectionResized.connect(self._handle_section_resized)
        self._header = header

        self._tree_view.setSortingEnabled(True)
        self._tree_view.sortByColumn(0, Qt.SortOrder.AscendingOrder)

        self._tile_view = _FileTileView(self)
        self._tile_view.setModel(self._model)
        self._tile_view.activated.connect(self._handle_index_activated)
        self._tile_view.setIconSize(QSize(128, 128))

        # 縦スクロールバーをウィンドウ右端に密着させるため、右枠線をテーマ側で消す。
        self._tree_view.setObjectName(FILE_BROWSER_VIEW_OBJECT_NAME)
        self._tile_view.setObjectName(FILE_BROWSER_VIEW_OBJECT_NAME)

        self._view_stack = QStackedWidget(self)
        self._view_stack.addWidget(self._tree_view)
        self._view_stack.addWidget(self._tile_view)
        self._selection_restore_controller = SelectionRestoreController(
            self,
            model=self._model,
            active_view=lambda: self._active_view(),
            apply_selection=lambda path, hint: (
                self._select_path(path) if hint is None else self._select_path(path, hint)
            ),
            defer_scroll=lambda path, hint: self._defer_settled_scroll(path, hint),
            has_current_selection=lambda: self._has_current_selection_in_current_directory(),
            select_first_row=lambda: self._select_first_row(),
            has_deferred_refresh=lambda: self._deferred_refresh_target is not None,
            refresh=lambda preserve: self._refresh_for_selection_restore(preserve),
        )
        self._sort_refresh_controller = SortRefreshController(
            self,
            model=self._model,
            header=self._header,
            tree_view=self._tree_view,
            selected_path=lambda: self._selected_index_path(),
            select_path=lambda path: self._select_path(path),
        )

        self._clipboard_controller = ClipboardController(
            model=self._model,
            tree_view=self._tree_view,
            tile_view=self._tile_view,
            selected_paths=lambda: self._selected_paths(),
            update_action_states=lambda: self._update_action_states(),
        )
        status_count_pool = QThreadPool.globalInstance()
        assert status_count_pool is not None
        self._status_controller = BrowserStatusController(
            current_path=lambda: self._current_path,
            is_active=lambda: self._is_active,
            selected_paths=lambda: self._selected_paths(),
            active_view=lambda: self._active_view(),
            tile_view=self._tile_view,
            update_action_states=lambda: self._update_action_states(),
            emit_status=lambda status: self.statusChanged.emit(status),
            selection_restore=self._selection_restore_controller,
            pool=status_count_pool,
        )
        # ファイル操作ジョブはワーカースレッドで破棄されるため、シグナル用の
        # QObject はジョブに持たせず1つだけ用意する。寿命はタブではなく
        # QApplication に預ける（転送中にタブを閉じても壊れないようにするため）。
        self._file_operation_signals = own_by_application(FileOperationSignals())
        self._file_operation_signals.finished.connect(self._handle_file_operation_job_finished)
        self._file_operation_jobs: list[FileOperationJob] = []
        self._file_operation_job_seq = 0
        self._file_operation_completions: dict = {}
        # 削除の体感ラグを切り分けるための計測用（詳細は operations_controller）。
        self._file_operation_requested_at: dict[int, float] = {}
        self._file_operation_requests: dict = {}
        self._pending_rows_changed_since: float | None = None
        self._delete_confirmation_open = False
        self._toggle_view_button = QToolButton(self)
        self._toggle_view_button.setText("Tile View")
        self._toggle_view_button.setToolTip("Toggle between tile and list views")
        self._toggle_view_button.clicked.connect(self._handle_view_toggle_clicked)
        preferred_name_column_width = (
            name_column_width
            if name_column_width and name_column_width > 0
            else self.DEFAULT_NAME_COLUMN_WIDTH
        )
        self._bound_selection_model: QItemSelectionModel | None = None
        self._view_mode_controller = ViewModeController(
            model=self._model,
            tree_view=self._tree_view,
            tile_view=self._tile_view,
            view_stack=self._view_stack,
            header=self._header,
            toggle_button=self._toggle_view_button,
            name_column_width=preferred_name_column_width,
            connect_selection_signals=lambda: self._connect_selection_signals(),
            select_pending_or_first_row=lambda: self._select_pending_or_first_row(),
            name_column_width_changed=lambda width: self.nameColumnWidthChanged.emit(width),
            media_ratio_threshold=self.MEDIA_RATIO_THRESHOLD,
            media_min_count=self.MEDIA_MIN_COUNT,
            media_scan_limit=self.MEDIA_SCAN_LIMIT,
        )
        self._create_actions()
        self._configure_header_sections()
        self._apply_name_column_width()

        self._path_edit = QLineEdit(self)
        self._path_edit.setClearButtonEnabled(True)
        self._address_bar_controller = AddressBarController(
            self,
            current_path=lambda: self._current_path,
            open_file=lambda path: self._open_file(path),
            navigate_to=lambda path: self.navigate_to(path),
            show_warning=lambda title, message: self._show_address_warning(title, message),
        )
        self._path_edit.returnPressed.connect(self._handle_path_entered)

        self._back_button = QToolButton(self)
        _configure_arrow_button(
            self._back_button,
            text="←",
            accessible_name="Back",
            tooltip="Go back (Alt+Left)",
        )
        self._back_button.clicked.connect(self.go_back)

        self._forward_button = QToolButton(self)
        _configure_arrow_button(
            self._forward_button,
            text="→",
            accessible_name="Forward",
            tooltip="Go forward (Alt+Right)",
        )
        self._forward_button.clicked.connect(self.go_forward)

        self._up_button = QToolButton(self)
        _configure_arrow_button(
            self._up_button,
            text="↑",
            accessible_name="Up",
            tooltip="Go to parent directory",
        )
        self._up_button.clicked.connect(self.go_up)

        self._refresh_button = QToolButton(self)
        self._refresh_button.setText("Reload")
        self._refresh_button.setToolTip("Refresh (F5)")
        self._refresh_button.clicked.connect(lambda: self.refresh(force=True))

        path_bar_layout = QHBoxLayout()
        # ルートレイアウトは右余白を持たないため、アドレスバー側で右余白を確保する。
        path_bar_layout.setContentsMargins(0, 0, 8, 0)
        path_bar_layout.setSpacing(6)
        path_bar_layout.addWidget(self._back_button)
        path_bar_layout.addWidget(self._forward_button)
        path_bar_layout.addWidget(self._up_button)
        path_bar_layout.addWidget(self._path_edit, stretch=1)
        self._tag_panel = TagPanel(self)
        self._tag_button = QToolButton(self)
        self._tag_button.setText("タグ")
        self._tag_button.setCheckable(True)
        self._tag_button.toggled.connect(self._tag_panel.toggle)
        path_bar_layout.addWidget(self._tag_button)
        path_bar_layout.addWidget(self._toggle_view_button)
        path_bar_layout.addWidget(self._refresh_button)

        root_layout = QVBoxLayout(self)
        # Windows Explorer と同様に、ファイル一覧の縦スクロールバーを右端ぴったりに置く。
        # 最大化時に画面の一番右までマウスを振り切っても、そのまま掴めるようにするため。
        root_layout.setContentsMargins(8, 8, 0, 8)
        root_layout.setSpacing(6)
        root_layout.addLayout(path_bar_layout)
        root_layout.addWidget(self._tag_panel)
        root_layout.addWidget(self._view_stack, stretch=1)

        self._is_scrolling_for_thumbnails = False

        self._thumbnail_request_timer = QTimer(self)
        self._thumbnail_request_timer.setInterval(30)
        self._thumbnail_request_timer.setSingleShot(True)
        self._thumbnail_request_timer.timeout.connect(
            lambda: self._request_visible_thumbnails(scrolling=True)
        )

        self._thumbnail_scroll_settle_timer = QTimer(self)
        self._thumbnail_scroll_settle_timer.setInterval(160)
        self._thumbnail_scroll_settle_timer.setSingleShot(True)
        self._thumbnail_scroll_settle_timer.timeout.connect(self._request_settled_thumbnails)

        self._thumbnail_idle_batch_timer = QTimer(self)
        self._thumbnail_idle_batch_timer.setInterval(220)
        self._thumbnail_idle_batch_timer.setSingleShot(True)
        self._thumbnail_idle_batch_timer.timeout.connect(
            lambda: self._request_visible_thumbnails(scrolling=False)
        )
        self._thumbnail_scheduler = FileBrowserThumbnailScheduler(
            request_timer=self._thumbnail_request_timer,
            scroll_settle_timer=self._thumbnail_scroll_settle_timer,
            idle_batch_timer=self._thumbnail_idle_batch_timer,
            is_active=lambda: self._is_active,
            set_scrolling=self._set_thumbnail_scrolling,
            request_visible=self._request_visible_thumbnail_batch,
        )

        # 明示的な再読込の仕上げは directoryLoaded だけが駆動する。このタイマーは、
        # 通知が届かなかった場合に保留状態を残さないための保険で、仕上げはしない。
        self._deferred_refresh_timer = QTimer(self)
        self._deferred_refresh_timer.setSingleShot(True)
        self._deferred_refresh_timer.setInterval(DEFERRED_REFRESH_FALLBACK_MS)
        self._deferred_refresh_timer.timeout.connect(self._abort_deferred_refresh)

        scroll_bars = (
            self._tree_view.verticalScrollBar(),
            self._tile_view.verticalScrollBar(),
            self._tree_view.horizontalScrollBar(),
            self._tile_view.horizontalScrollBar(),
        )
        for scroll_bar in scroll_bars:
            assert scroll_bar is not None
            scroll_bar.valueChanged.connect(self._on_scroll)

        self._model.directoryLoaded.connect(self._on_directory_loaded)
        self._source_model.set_show_hidden(show_hidden)
        self._apply_media_mode()

    @property
    def show_hidden(self) -> bool:
        """隠し項目を一覧に出しているか。"""
        return self._source_model.show_hidden

    def set_show_hidden(self, show: bool, *, reload: bool = True) -> None:
        """隠し項目の表示を切り替える。

        表示中のタブでは、モデル側で読み直しが走る。``reload=False`` なら値の
        更新だけに留める（見えていないビューのために走査を起こさないため）。
        """
        self._source_model.set_show_hidden(show, reload=reload)
