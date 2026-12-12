"""列表与阅读屏的配套部件：站点 tab、信息流边栏项、主屏的列表视图、阅读屏正文容器。

纯展示/输入部件，不含屏级状态，也不认识任何屏：控件要屏做事就 post_message
（SourceTabPressed / FeedNavPressed / ViewScrolled / ViewResized），屏在自己的
处理器里接——ui.widgets 不 import ui.screens，依赖方向只有 screens -> widgets。

ViewScrolled / ViewResized 是滚动加载的两种触发源：主列表与阅读屏的正文容器
发的是同一对消息，两边的屏用同名的处理器接（补货引擎在 ui/scroll_load.py）。
"""

from __future__ import annotations

from typing import Any, ClassVar

from textual import events
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.events import Resize
from textual.geometry import Size
from textual.message import Message
from textual.scrollbar import ScrollTo
from textual.timer import Timer
from textual.widgets import Static

from feedscope.ui import Bindings
from feedscope.ui.layout import RESIZE_DEBOUNCE
from feedscope.ui.markup import escape
from feedscope.ui.virtual_list import VirtualList


class SourceTabPressed(Message):
    """顶部站点 tab 被点击：与 Tab 循环共用同一条切源路径。"""

    def __init__(self, idx: int) -> None:
        self.idx = idx
        super().__init__()


class FeedNavPressed(Message):
    """左侧信息流项被点击：与 ←/→ 共用同一条切流路径。"""

    def __init__(self, idx: int) -> None:
        self.idx = idx
        super().__init__()


class ViewResized(Message):
    """滚动容器的视口改了尺寸：width = 改宽了。阅读屏据此整屏重排；主列表的行由
    列表控件自己按新宽重折，主屏只需要据此看补不补货。

    只改高时不报改宽——折行只看宽度；但两边都要据此看补不补货（视口变高，原来的
    内容可能不够铺满）。"""

    def __init__(self, *, width: bool) -> None:
        self.width = width
        super().__init__()


class ViewScrolled(Message):
    """滚动容器滚动了：宿主屏据此判断离已加载内容的底部够不够近，近就预取下一批。

    滚轮、翻页键、拖滚动条、光标下移出视口带动的滚动都算——内容高度不一（标题
    折行、楼层长短），「离底部多远」只有容器量得准，所以控件只报「滚了」，取不取
    由宿主屏定。"""


class SourceTab(Static):
    """顶部站点 tab：显示源名，点击切到该源；高亮由 CSS class 决定。

    不可聚焦（can_focus=False 默认）：点击不抢列表焦点，Tab 键语义完全不变。
    """

    def __init__(self, idx: int, label: str, active: bool) -> None:
        super().__init__(
            escape(label),  # 源名是文案键解析值，转义只是与 FeedNavItem 同一口径
            id=f"source-tab-{idx}",
            classes="source-tab" + (" source-tab-active" if active else ""),
        )
        self.idx = idx

    def on_click(self) -> None:
        self.post_message(SourceTabPressed(self.idx))


class FeedNavItem(Static):
    """左侧信息流项：流名 + 未读角标，点击切流（键盘走边栏态 ↑/↓）；高亮由 CSS class 决定。"""

    def __init__(self, idx: int, label: str, active: bool, unread: int = 0) -> None:
        # 角标是纯数字不进 i18n；≥1000 显示 999+ 防撑爆 16 宽边栏，0 不占位。
        # 订阅型源的 label 是订阅名（用户数据，Telegram 取自第三方频道名）：
        # Static 默认解析 markup，'[AI] 周刊' 会被当样式标签吞掉、含闭合标记的
        # 抛 MarkupError——必须转义后再拼（0.4.1 修的是花括号经 t() 崩溃，这类没盖住）
        safe = escape(label)
        text = f"{safe} [dim]{unread if unread < 1000 else '999+'}[/dim]" if unread else safe
        super().__init__(
            text,
            id=f"feed-nav-{idx}",
            classes="feed-nav-item" + (" feed-nav-active" if active else ""),
        )
        self.idx = idx

    def on_click(self) -> None:
        self.post_message(FeedNavPressed(self.idx))


class FeedListView(VirtualList):
    """主屏的列表视图：Tab/Shift+Tab 切网站（widget 层绑定压过 Screen 焦点切换）。

    导航键改派为裸动作名（不带 app. 前缀）：沿焦点链冒泡到主屏的
    action_nav_*（列表是主屏唯一可聚焦控件，主屏常态下必经此路）。
    """

    BINDINGS: ClassVar[Bindings] = [
        # 切站键位页脚不亮（极简页脚只留 f1/^q，提示全在 F1 帮助页）：
        # Tab 是切站唯一键位，来路在帮助页与 README 键位表
        Binding("tab", "screen.next_source", "bindings.switch_source", show=False),
        Binding("shift+tab", "screen.prev_source", "bindings.switch_source", show=False),
        # ↑/↓/Enter 同键改派主屏导航动作（压过列表原生的光标移动 / 打开）：
        # 焦点在列表上是主屏常态，区域焦点 _pane 决定这组键到哪——
        # 逻辑集中在主屏，这里只负责把键活着送过去
        Binding("up", "screen.nav_up", show=False),
        Binding("down", "screen.nav_down", show=False),
        Binding("enter", "screen.nav_enter", show=False),
        # 翻页四键（移光标）同理：键盘在边栏/源栏时去翻一个看不见的列表，违反
        # 「焦点在哪键就作用在哪」——归主屏按区域焦点分派
        Binding("home", 'screen.nav_scroll("home")', "bindings.page_home", show=False),
        Binding("end", 'screen.nav_scroll("end")', "bindings.page_end", show=False),
        Binding("pageup", 'screen.nav_scroll("pageup")', "bindings.page_up", show=False),
        Binding(
            "pagedown", 'screen.nav_scroll("pagedown")', "bindings.page_down", show=False
        ),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_width = 0
        self._last_height = 0
        self._rewrap = False  # 本轮防抖窗内改过宽：到点报「视口变了」（窗内只改高则不报）
        self._resize_timer: Timer | None = None

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        """滚动位置变了就报给主屏：↓ 键把光标移出视口时列表自己会滚，与滚轮同一条路，
        不必另报光标。重建期间的中间值（清屏时被钳回 0）主屏不认——它按处理时刻的
        实际几何重新量。"""
        super().watch_scroll_y(old_value, new_value)
        self.post_message(ViewScrolled())

    def on_resize(self, event: Resize) -> None:
        wider = event.size.width != self._last_width
        taller = event.size.height != self._last_height
        if not (wider or taller):
            return
        self._last_width, self._last_height = event.size.width, event.size.height
        if not self.rows:
            return  # 首布局（尚无行）不算；空列表重排也是空转——判断必须在这一刻做：
            # 推迟到消息送达时，首布局的那次 resize 会在防抖后补一发，把
            # 期间已换到前台的屏（详情 / 弹层）刚写的状态行盖掉
        self._rewrap = self._rewrap or wider
        # 拖拽改宽连发 Resize，稳定后再通知（防抖与详情屏同款）；行本身已按新宽
        # 重折（VirtualList.on_resize），这里报的是「要不要补货」
        if self._resize_timer is not None:
            self._resize_timer.stop()
        self._resize_timer = self.set_timer(RESIZE_DEBOUNCE, self._settle)

    def _settle(self) -> None:
        """防抖到点：报告「我的视口改了尺寸」。首布局 / 空列表的重排是空转，由屏判断。"""
        self._resize_timer = None
        rewrap, self._rewrap = self._rewrap, False
        self.post_message(ViewResized(width=rewrap))

    def on_unmount(self) -> None:
        if self._resize_timer is not None:
            self._resize_timer.stop()
            self._resize_timer = None
        self._rewrap = False


class ReadingBody(VerticalScroll):
    """阅读屏的正文容器（问题 / 回答全文 + 楼层 + 尾行）：滚动与改尺寸报给屏。

    滚动是详情屏楼层、回答屏评论滚动加载的触发源；视口改了尺寸后屏要按新视口看
    内容还铺不铺得满。与主列表的 FeedListView 发同一对消息。不防抖：重排的防抖在
    屏那一层（ReadingScreen.on_resize），这里只把「尺寸变了」如实报上去。

    滚动键全瞬时：Textual 默认的 Home/End 是 1 秒动画、PgUp/PgDn 是 50 行/秒的
    匀速滚动——翻页是「换一页看」，不是看它滚过去。End 贴底跟随（stick_to_end）：
    按过 End 而内容还没到头时，新加载的楼层上屏后视口继续贴着底，一路跟到完；
    用户自己再滚（滚轮 / 别的键 / 拖滚动条）就不再跟。

    只认视口自己的宽高变化。Resize 不等于视口变了：新露出的部件、滚动重排的部件
    也会收到。补货只该由「视口真的变了」触发——一批上屏只算内容变长，引擎的补货
    循环自己会接着量；在这里再报一次，等于绕过它的轮数上限。"""

    BINDINGS: ClassVar[Bindings] = [
        Binding("home", "page_home", show=False),
        Binding("end", "page_end", show=False),
        Binding("pageup", "page_up", show=False),
        Binding("pagedown", "page_down", show=False),
        Binding("up", "line_up", show=False),
        Binding("down", "line_down", show=False),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_width = 0  # 与初值比对：首布局（0 → 实际宽）也算改宽
        self._last_height = 0
        self.stick_to_end = False  # End 键按过、内容没到头：内容长高后继续贴底

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self.post_message(ViewScrolled())

    def on_resize(self, event: Resize) -> None:
        wider = event.size.width != self._last_width
        taller = event.size.height != self._last_height
        if not (wider or taller):
            return  # 视口没变：补货循环自己会接着量，不用再触发
        self._last_width, self._last_height = event.size.width, event.size.height
        self.post_message(ViewResized(width=wider))

    # ---- 滚动键：瞬时 ----

    def action_page_home(self) -> None:
        self.stick_to_end = False
        self.scroll_home(animate=False, immediate=True)

    def action_page_end(self) -> None:
        self.stick_to_end = True
        self.scroll_end(animate=False, immediate=True)

    def action_page_up(self) -> None:
        self.stick_to_end = False
        # 直接 scroll_to 而不是 scroll_page_up：后者要等一帧刷新才滚，同一帧里连按
        # 两次翻页算出的是同一个目标，丢一页
        self.scroll_to(
            y=self.scroll_y - self.scrollable_content_region.height, animate=False, immediate=True
        )

    def action_page_down(self) -> None:
        self.stick_to_end = False
        self.scroll_to(
            y=self.scroll_y + self.scrollable_content_region.height, animate=False, immediate=True
        )

    def action_line_up(self) -> None:
        self.stick_to_end = False
        self.scroll_up(animate=False, immediate=True)

    def action_line_down(self) -> None:
        self.stick_to_end = False
        self.scroll_down(animate=False, immediate=True)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.stick_to_end = False  # 滚轮是用户自己在滚：不再贴底（滚动本体归 Textual）

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.stick_to_end = False

    def _on_scroll_to(self, message: ScrollTo) -> None:
        """ScrollTo 是消息形式送达的滚动（拖滚动条；不经 immediate 的程序滚动）：是用户
        或别处在挪视口，贴底跟随到此为止。贴底跟随自己走的是 immediate 的直达路径，
        不经这里。"""
        self.stick_to_end = False

    def _size_updated(
        self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True
    ) -> bool:
        """内容长高了：贴底跟随中的话这一刻就贴到底（不等下一帧，新楼层不会先在
        视口下面冒出来再把页面拽下去）。"""
        before = self.virtual_size.height
        resized = super()._size_updated(size, virtual_size, container_size, layout)
        if self.stick_to_end and self.virtual_size.height > before:
            self.scroll_end(animate=False, immediate=True)
        return resized
