"""バッチレイアウトのやり直しで、スクロール位置が飛ばないように保つ仕組み。

``_FileTileView`` は :attr:`QListView.LayoutMode.Batched` を使う（大量ファイルの
フォルダでGUIスレッドを止めないため）。このモードでは行が増減するたびに
レイアウトが最初からやり直され、途中の段階ではスクロールバーの最大値が
実際より小さくなる。現在値はその小さい最大値へ丸められ、レイアウトが
終わって最大値が戻っても、値は戻らない。

そのため、外部アプリがフォルダ内のファイルを移動・削除しただけで、
見ていた位置が上へ飛んでいた（再生中の動画を移動したときに顕著）。

ここでは行が増減する直前の位置を覚え、レイアウトが進んで最大値が戻った
ところで書き戻す。``scrollTo()`` のような明示的なスクロールが入ったら、
そちらを優先して保留は捨てる。
"""

from __future__ import annotations

from PyQt6.QtCore import QModelIndex, QObject, QPersistentModelIndex, QPoint, QSize, QTimer
from PyQt6.QtWidgets import QListView, QScrollBar

from ..file_browser_visible import tile_probe_step

# レイアウトが何度かに分けて進むあいだだけ書き戻したい。これを過ぎたら、
# もう自分たちの知らない理由で動いた位置とみなして手を引く。
RESTORE_WINDOW_MS = 2_000


def restored_scroll_value(pending: int | None, current: int, maximum: int) -> int | None:
    """書き戻すべきスクロール位置を返す。戻す必要がなければ ``None``。

    まだ最大値が保留位置に届いていない（レイアウトが途中）ときは、書き戻しても
    また丸められるだけなので何もしない。
    """
    if pending is None or pending == current:
        return None
    if maximum < pending:
        return None
    return pending


class BatchedLayoutScrollKeeper(QObject):
    """行の増減をまたいで、縦スクロール位置を保つ。"""

    def __init__(self, scroll_bar: QScrollBar, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._scroll_bar = scroll_bar
        self._pending: int | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(RESTORE_WINDOW_MS)
        self._timer.timeout.connect(self.cancel)
        scroll_bar.rangeChanged.connect(self._handle_range_changed)
        scroll_bar.sliderPressed.connect(self.cancel)
        scroll_bar.actionTriggered.connect(lambda _action: self.cancel())

    @property
    def pending_value(self) -> int | None:
        return self._pending

    def remember(self) -> None:
        """いまのスクロール位置を、レイアウトのやり直しに備えて覚える。"""
        value = self._scroll_bar.value()
        if value <= 0:
            self.cancel()
            return
        self._pending = value
        self._timer.start()

    def cancel(self) -> None:
        self._pending = None
        self._timer.stop()

    def _handle_range_changed(self, _minimum: int, maximum: int) -> None:
        target = restored_scroll_value(self._pending, self._scroll_bar.value(), maximum)
        if target is None:
            return
        self._scroll_bar.setValue(target)


def anchored_scroll_value(
    *,
    item_top: int,
    item_height: int,
    anchor_y: int,
    current: int,
    viewport_height: int,
    maximum: int,
) -> int:
    """基準項目をビューポート上の ``anchor_y`` に置くためのスクロール値を返す。

    ``item_top`` は現在のスクロール値で見たときの、項目上端のビューポート座標。
    ビューポートが低くなって ``anchor_y`` の位置では項目がはみ出す場合は、
    項目全体が見える位置まで上げる。範囲外の値は ``0..maximum`` へ丸める。
    """
    desired_y = min(anchor_y, max(0, viewport_height - item_height))
    target = current + item_top - desired_y
    return max(0, min(target, maximum))


class ResizeScrollAnchor(QObject):
    """幅の変化でレイアウトがやり直される間、見えていた項目の位置を保つ。

    画面の回転などでタイルビューの幅が変わると、``ResizeMode.Adjust`` の
    ビューは列数を変えてレイアウトを最初からやり直す。``Batched`` では途中の
    最大値へスクロール値が丸められ、表示が先頭付近へ飛んだまま戻らない。
    しかも列数が変わるので、元のスクロール値をそのまま書き戻しても同じ場所は
    映らない。

    そこでリサイズの直前に、見えている項目（見えていればカレント項目、
    なければ左上の項目）とそのビューポート上の位置を覚え、レイアウトが進む
    たびにその項目が同じ位置へ来るよう書き戻す。ユーザーのスクロール操作や
    ``cancel()`` が入ったら手を引く。
    """

    def __init__(self, view: QListView, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._view = view
        self._anchor: QPersistentModelIndex | None = None
        self._anchor_y = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(RESTORE_WINDOW_MS)
        self._timer.timeout.connect(self.cancel)
        scroll_bar = view.verticalScrollBar()
        assert scroll_bar is not None
        self._scroll_bar = scroll_bar
        scroll_bar.rangeChanged.connect(self._handle_range_changed)
        scroll_bar.sliderPressed.connect(self.cancel)
        scroll_bar.actionTriggered.connect(lambda _action: self.cancel())

    @property
    def pending(self) -> bool:
        return self._anchor is not None

    def remember(self, old_size: QSize | None = None) -> None:
        """いま見えている項目を、レイアウトのやり直しに備えて覚える。"""
        if self._anchor is not None:
            # リサイズが続けて届いた。丸められる前に覚えた基準を保ち、期限だけ延ばす。
            self._timer.start()
            return
        if self._scroll_bar.value() <= 0:
            return
        index = self._anchor_index(old_size)
        if not index.isValid():
            return
        self._anchor = QPersistentModelIndex(index)
        self._anchor_y = self._view.visualRect(index).top()
        self._timer.start()

    def cancel(self) -> None:
        self._anchor = None
        self._timer.stop()

    def _anchor_index(self, old_size: QSize | None) -> QModelIndex:
        viewport = self._view.viewport()
        if viewport is None:
            return QModelIndex()
        area = viewport.rect()
        # resizeEvent 時点で viewport は新しいサイズだが、項目は旧配置のまま。
        if old_size is not None and old_size.isValid():
            area.setSize(old_size)
        current = self._view.currentIndex()
        if current.isValid() and area.contains(self._view.visualRect(current).center()):
            return current
        # 上の行から順に、左端に近い項目を探す。
        step = tile_probe_step(self._view.iconSize().width())
        for y in range(area.top(), area.bottom() + 1, step):
            for x in range(area.left(), area.right() + 1, step):
                index = self._view.indexAt(QPoint(x, y))
                if index.isValid():
                    return index
        return QModelIndex()

    def _handle_range_changed(self, _minimum: int, maximum: int) -> None:
        anchor = self._anchor
        if anchor is None:
            return
        if not anchor.isValid():
            self.cancel()
            return
        rect = self._view.visualRect(QModelIndex(anchor))
        if rect.isEmpty():
            # Batched でまだ配置されていない。次の段階を待つ。
            return
        viewport = self._view.viewport()
        assert viewport is not None
        target = anchored_scroll_value(
            item_top=rect.top(),
            item_height=rect.height(),
            anchor_y=self._anchor_y,
            current=self._scroll_bar.value(),
            viewport_height=viewport.height(),
            maximum=maximum,
        )
        if target != self._scroll_bar.value():
            self._scroll_bar.setValue(target)
