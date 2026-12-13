"""全屏阅读屏的共享骨架，两层收口：

- ReadingScreen（所有阅读屏）：Header + 正文滚动容器 + Footer 的屏级机械件
  ——Esc 返回、resize 防抖重排、尾行 hint 生命周期、副标题保存恢复、
  卸载清理（停定时器 + 关 loader）。阅读屏家族的公共样式也挂在这层
  （DEFAULT_CSS 沿 MRO 合并，子类 CSS 只写自己的增量，不再字符串拼接）。
- PagedReadingScreen（loader 驱动的分页阅读屏，detail.py / answer.py）：
  「首批 → 滚动加载增量」的动线机械件——滚动加载的宿主契约（引擎与主列表
  共用，在 ui/scroll_load.py：没铺满视口就续拉，滚近底部预取）、Ctrl+N 分派
  （手动出口；首载失败态转重试，首载撞的是限流则进冷却、到点自己重走首载）、
  取一批的陈旧 loader 守卫与尾行状态机
  （到头 → EOF 标记，没到头 → 加载预告）、←/→ 换目标的取消在途 / 换出旧
  loader / 压暗旧内容等新内容到手再换。DetailLoader 与 Comment 同形
  （load_more/done/close），问题屏与回答屏各自的翻页机械件在这里唯一实现。

语义样式类（子类直接用，规则只此一份）：
- .read-title/.read-meta/.read-main：标题行 / 元信息行 / 主正文
- .floor-head/.floor-body：楼层头 / 楼层正文（含 .sub 缩进变体）
- .tail-line：尾部状态行（加载预告 / EOF 标记 / 空态），细分
  .tail-hint（加载预告）/ .tail-eof（（没有更多…）·（完））/ .tail-cooldown（限流暂停）
- ReadingBody.switching：←/→ 换篇在途，正文区里的旧内容压暗（见 _retarget）
- .read-status：屏内常驻的状态行（登录指引 / 加载失败）
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import math
from abc import abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from textual.binding import Binding
from textual.events import Resize
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Label, Markdown, Static

from feedscope.core.errors import LoginRequired
from feedscope.core.i18n import t
from feedscope.core.loaders import CommentLoader, DetailLoader
from feedscope.core.models import DetailDoc, FeedItem
from feedscope.core.source import Source
from feedscope.core.text import links_in
from feedscope.ui import Bindings, feedback, tui_of
from feedscope.ui.labels import retranslate_bindings
from feedscope.ui.launch import copy_link, open_link
from feedscope.ui.layout import RESIZE_DEBOUNCE, md_body_width
from feedscope.ui.markup import escape
from feedscope.ui.screens.help import push_help
from feedscope.ui.screens.links import LinkPickerScreen
from feedscope.ui.scroll_load import ScrollLoad, child_heights, cooldown_for, in_front
from feedscope.ui.widgets import ReadingBody, ViewResized, ViewScrolled

if TYPE_CHECKING:
    from feedscope.ui.app import FeedScopeApp  # 运行时导入会与 app.py 成环

logger = logging.getLogger(__name__)


def divider() -> Static:
    """全宽分隔线（dim 灰）：楼层/区块之间的边界，超宽由容器裁掉。"""
    return Static("[dim]" + "─" * 200 + "[/dim]", classes="answer-divider")


def dim_line(text: str, **kwargs: Any) -> Static:
    """dim 灰的一行尾注（EOF 标记 / 空态等同族）：markup 只写一次；text 按纯文本
    转义——调用方给的是 t() 文案，但出口不假设来源（见 tests/ui/test_markup_sinks.py）。"""
    return Static(f"[dim]{escape(text)}[/dim]", **kwargs)


def floor_head(
    lead: str, author: str, fields: Sequence[str], *, classes: str, name: str | None = None
) -> Static:
    """楼层头部件：lead（如「回答 3」；空 = 无编号的子回复头）+ 署名 + dim 字段串。

    问题屏的楼层头 / 回答屏的评论头与子回复头三处同构，收进阅读屏家族
    共享（与 divider / dim_line 同层）；fields 里的空串自动略过。
    """
    parts: list[str] = []
    if lead:
        parts.append(f"[b]{lead}[/b]")
    parts.append(f"[b]{escape(author)}[/b]")
    parts.extend(f"[dim]{escape(x)}[/dim]" for x in fields if x)
    return Static("  ".join(parts), classes=classes, name=name)


def body_markdown(markdown: str, **kwargs: Any) -> list[Widget]:
    """正文的 Markdown 部件：源文本为空就不出部件（返回空表，调用方直接 extend）。

    空 Markdown 上屏后是 0 高；而正文容器靠「子部件全都量到高度」判断布局做完
    （ScrollLoad.settle），天生 0 高的子部件会让它白等几轮才退回只看稳定。"""
    return [Markdown(markdown, **kwargs)] if markdown.strip() else []


# 正文统一格式（所有源同形）：Markdown 标题抹平成段落样式——Textual 缺省
# 给 H1 居中加粗、H2 下划线、H3 加粗、H5/H6 甚至 ansi_cyan，且 Header 基类
# color $text（auto 87%，比正文亮）+ margin 2 0 1 0；统一为正文的前景色/
# 样式/对齐/边距（App 基类 color: $foreground，段落即继承它），标题不再有
# 专属版式。蓝色与下划线只留给链接（theme.variables）。
# 这条必须进各屏的 CSS 而非 DEFAULT_CSS：要压过 Markdown 组件自带的
# DEFAULT_CSS（屏级 DEFAULT_CSS 压不过 widget 自己的，CSS 才压得过），
# 两屏以常量拼接共享。
READING_CSS = """
MarkdownH1, MarkdownH2, MarkdownH3, MarkdownH4, MarkdownH5, MarkdownH6 {
    color: $foreground;
    background: transparent;
    text-style: none;
    content-align: left middle;
    margin: 0 0 1 0;
}
"""


class ReadingScreen(Screen[None]):
    """阅读屏基类：resize 防抖整屏重排 + hint 生命周期 + 副标题/定时器/ loader 清理。

    子类契约（全部抽象）：
    - _body_scroll：正文滚动容器（重排/挂载的目标）
    - _render_doc：整屏渲染（首批与重排共用同一条路径）
    - _hint_widget：尾行动线预告
    - _reset_render_state：换目标/重排前清渲染态（楼层序号等子类字段）
    - _close_loader：卸载时关闭持有的 loader（幂等，出错自己吞）
    - _rerender_begin / _rerender_end：整屏重排的首尾钩子（分页子类：先等在途的
      一批落地、收尾时按几何补货）
    子类自管 _rendered 的置位时机（首批渲染完成才吃 resize 重排）。
    """

    BINDINGS: ClassVar[Bindings] = [Binding("escape", "back", "bindings.back")]

    # 家族共享样式挂 DEFAULT_CSS（沿 MRO 与子类 CSS 合并）：子类 CSS 只写
    # 增量，原先五对逐字相同的规则（问题屏标题 ↔ 回答屏标题等）归位成语义
    # 类；正文部件不设 id，寻址一律走类名。例外见 READING_CSS（要压过 widget
    # 自带 DEFAULT_CSS 的规则）
    DEFAULT_CSS = """
    /* 楼层/区块分隔线（divider()）：两屏共用，超宽由容器裁掉 */
    .answer-divider { width: 1fr; height: 1; }

    /* 标题行（加粗 + ascii 边框）与元信息行 */
    .read-title { text-style: bold; padding: 1 2; border: ascii; width: 1fr; text-wrap: wrap; }
    .read-meta { padding: 0 2; }
    /* 主正文（问题描述 / 回答全文） */
    .read-main { padding: 0 2; }
    /* 楼层头（窄终端长头折行不裁剪）与楼层正文 */
    .floor-head { padding: 1 2 0 2; text-wrap: wrap; }
    .floor-body { padding: 0 2; }
    /* 子回复的缩进变体（回答屏的楼中楼） */
    .floor-head.sub, .floor-body.sub { margin-left: 3; }
    /* 尾部状态行（加载预告 / EOF 标记 / 空态） */
    .tail-line { padding: 1; }
    /* 阅读屏的状态行（登录指引 / 加载失败）：红字；它是纯文本出口，不做标记解析 */
    .read-status { color: $error; }
    /* 换篇在途：上一篇压暗留在屏上，新内容到手才换（PagedReadingScreen._retarget） */
    ReadingBody.switching > * { opacity: 0.45; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._prev_sub_title: str | None = None  # 进屏前的 Header 副标题（退屏恢复）
        self._rendered = False  # 首批已上屏；此后 resize 才需要重排
        self._rendered_width = 0  # 渲染时实际使用的容器宽（首布局前渲染 = 0，见 _render_done）
        self._last_width = 0
        self._resize_timer: Timer | None = None
        self._hint: Static | None = None

    @abstractmethod
    def _body_scroll(self) -> ReadingBody:
        """正文滚动容器。"""

    @abstractmethod
    async def _render_doc(self) -> None:
        """整屏渲染（首批与 resize 重排共用；单次 mount = 单次布局）。"""

    @abstractmethod
    def _hint_widget(self) -> Static:
        """尾行动线预告（只留 Footer 没有的语义增量）。"""

    @abstractmethod
    def _reset_render_state(self) -> None:
        """换目标/重排前清渲染态（楼层序号归零等）。"""

    @abstractmethod
    async def _close_loader(self) -> None:
        """卸载时关掉持有的 loader（幂等，出错自己吞）。"""

    @abstractmethod
    async def _mount_body(self) -> None:
        """on_mount 的屏内钩子：聚焦正文容器 + 触发首载（两个子类都是先
        focus 再走各自的首载动线，无共享实现）。"""

    @abstractmethod
    async def _rerender_begin(self) -> None:
        """整屏重排开始前（分页子类：先等在途的一批落地、停掉自动加载）。"""

    @abstractmethod
    async def _rerender_end(self) -> None:
        """整屏重排收尾（分页子类：内容量完，按几何看要不要补）。"""

    async def on_mount(self) -> None:
        retranslate_bindings(self)  # 键式键位文案解析（bindings.*），见 ui/labels.py
        self._prev_sub_title = self.app.sub_title
        await self._mount_body()

    # ---- resize 重排：拖拽改宽连发 Resize，稳定后整屏重排（不重新抓取）----

    def _render_done(self) -> None:
        """首批上屏完成（子类在 _render_doc 后调用）：记录渲染实际使用的容器宽。

        折行宽取自当时的 region.width——若渲染发生在首布局之前（零请求的
        详情/回答屏会这样），宽度是 0、正文被钳到最小宽挤压在左侧；resize
        重排的触发条件与这里记录的宽度比对（而非跳过「第一次」），这种
        渲染后的首个 Resize 就会整屏重排自愈，不用用户手动改窗口救。
        """
        self._rendered = True
        self._rendered_width = self._body_scroll().region.width

    def on_resize(self, event: Resize) -> None:
        if event.size.width in (self._last_width, self._rendered_width):
            self._last_width = event.size.width
            return  # 宽度没变 / 与渲染时同宽：无需重排（含首布局——渲染即按此宽）
        self._last_width = event.size.width
        if not self._rendered:
            return
        if self._resize_timer is not None:
            self._resize_timer.stop()
        self._resize_timer = self.set_timer(RESIZE_DEBOUNCE, self._rerender)

    def _rerender(self) -> None:
        if not self._rendered:
            return
        scroll_y = self._body_scroll().scroll_y
        # 重排后阅读位置原样恢复：换篇在途的贴底跟随不该把恢复的位置又拽到底
        self._body_scroll().stick_to_end = False
        # 同一屏同时只跑一次重排：连续 resize 的后一次要取代前一次，避免两套
        # remove_children/mount 交错出重复楼层
        self.run_worker(self._rerender_body(scroll_y), group="rerender", exclusive=True)

    async def _rerender_body(self, scroll_y: float) -> None:
        await self._rerender_begin()
        body = self._body_scroll()
        await body.remove_children()
        self._hint = None
        self._reset_render_state()
        try:
            await self._render_doc()
        except Exception:
            # 屏幕正在被关闭：放弃重排（不让收尾期的异常冒成崩溃）。别的渲染错误也会
            # 落在这里——记一笔，日志里查得到，不至于「屏空了却什么线索都没有」
            logger.debug("re-layout abandoned (the screen is closing)", exc_info=True)
            return
        self._render_done()  # 重排后的折行宽才是当前有效宽
        # 重排后恢复阅读位置（内容高度要等一次刷新才更新，故延后滚动）
        body.call_after_refresh(body.scroll_to, y=scroll_y, animate=False)
        await self._rerender_end()

    # ---- 尾行 hint 的挂载/摘除（随楼层增删反复挂载，class 不用 id 防撞重）----

    async def _mount_hint(self) -> None:
        self._remove_hint()
        self._hint = self._hint_widget()
        await self._body_scroll().mount(self._hint)

    def _remove_hint(self) -> None:
        if self._hint is not None:
            w, self._hint = self._hint, None
            # 同步发起摘除（屏正被拆除时 remove 抛错就算了）；重复挂载的防护靠 class 不用 id
            with contextlib.suppress(Exception):
                w.remove()

    # ---- 键位与清理 ----

    def action_back(self) -> None:
        self.app.pop_screen()

    async def on_unmount(self) -> None:
        if self._resize_timer is not None:
            self._resize_timer.stop()
            self._resize_timer = None
        if self._prev_sub_title is not None:
            self.app.sub_title = self._prev_sub_title
        await self._close_loader()


class PagedReadingScreen(ReadingScreen):
    """分页阅读屏：滚动加载动线 / 尾行状态机 / ←/→ 换目标重载的唯一实现。

    子类注入（全部抽象或声明）：
    - _worker_group：本屏取数 worker 的组名（首载/重试/翻页同组互斥；换目标
      与卸载时整组取消，重排组 rerender 一并取消——在途重排不能再拿旧 doc 渲）
    - _mount_batch(new)：把一批新楼层渲染上屏（楼层部件是屏差异）
    - _retry()：首载失败后的原地重试（摘失败行重走首载）
    - _next_target / _no_target_text / _adopt_target：←/→ 换目标三件套
      （拿相邻目标、边界反馈文案、收下目标重走首载）

    契约：self.loader 是本屏的翻页 loader（None = 首载失败或在途，Ctrl+N
    转重试——首载撞的是限流时冷却中不重试，到点屏在前台就自己重走首载，见
    _note_first_load_failure）；_exhausted 只由本层的尾行状态机与子类首载置位。
    楼层词 _unit 与词汇表键位文案来自源声明（Source 的 *_unit_label）。
    """

    _worker_group: ClassVar[str]  # 本屏取数 worker 的组名（两个子类各声明，无默认）
    source: Source  # 源实例（失败文案与能力判定）
    item: FeedItem  # 正在读的条目（Ctrl+O 与屏间传递）
    loader: DetailLoader | CommentLoader | None = None
    _exhausted: bool = False  # 翻页对象已到头，再取也没有

    def __init__(self) -> None:
        super().__init__()
        # 滚动加载协作者，与主列表（FeedFlow.fill）是同一台引擎。worker 挂在本屏
        # 名下、与首载 / 重试同组：←/→ 换目标取消整组时，在途的一批跟着作废
        self.fill = ScrollLoad(self, self, group=self._worker_group)
        # 正文处于定稿态（首批 / 上一批 / 重排都已上屏收尾）：只有这时才量几何、
        # 取下一批。首载在途、换目标、重排的半路上几何不准，往正在拆的屏上挂一批
        # 也会丢批或重复挂（见 can_load）
        self._settled = False
        # ←/→ 换篇在途：屏上还是上一篇的内容（压暗着），新内容到了才换
        # （见 _retarget / _replace_body）。这时「对正在读的这一篇」的动作都不做
        self._switching = False

    @property
    def _tui(self) -> FeedScopeApp:
        """self.app 的收窄视图（cast 收口在 ui.tui_of），同主屏家族。"""
        return tui_of(self)

    def _note_auth_failure(self, exc: Exception) -> None:
        """翻页/评论撞 LoginRequired：记会话失效（Ctrl+U 此后直接给登录框）。

        半失效会话的 cookie 还躺在 profile 里，判登只看 cookie 在不在——
        不记的话 Ctrl+U 会弹「登出」框，得先登出才能重登。其余异常不动作
        （语义与 detail.py 首载分支同一套，见 AccountFlow.stale）。
        """
        if isinstance(exc, LoginRequired):
            self._tui.accounts.mark_stale(self.source)

    # 阅读中随手收藏是主场景：详情 / 评论两屏共用这一份（评论屏的 item 是
    # 问题条目——收藏的语义就是「这一篇」）；列表屏的 Ctrl+F 在 MainScreen。
    # Ctrl+Y 复制链接与 Ctrl+O 同源（_browser_url——回答屏自动带楼层直达）；
    # ctrl+n / ctrl+o 两屏同键同义，上提到这层（回答屏的源词汇表重标照常
    # 作用于运行期注册表）。页脚只留 Esc 返回 + F1 帮助（其余键提示退入
    # F1，绑定照常）
    BINDINGS: ClassVar[Bindings] = [
        Binding("ctrl+f", "favorite", "bindings.favorite", show=False),
        Binding("ctrl+y", "copy_link", "bindings.copy", show=False),
        Binding("ctrl+n", "more", "bindings.more", show=False),
        Binding("ctrl+o", "open_browser", "bindings.browser", show=False),
        Binding("ctrl+r", "toggle_read", "bindings.toggle_read", show=False),
        Binding("ctrl+g", "links", "bindings.links", show=False),
        Binding("f1", "help", "bindings.help"),
    ]

    def action_help(self) -> None:
        """F1：键位帮助（全局 + 本屏，从声明自动生成；入口收口在 push_help）。"""
        push_help(self)

    def _guard_switching(self) -> bool:
        """换篇在途：屏上是上一篇、字段里已经是下一篇——收藏 / 复制 / 打开 /
        换已读做的都是「屏上看不见的那一篇」，一律不做，给一句加载中。"""
        if self._switching:
            feedback.info(self.app, t("read.still_loading"))
            return True
        return False

    def action_toggle_read(self) -> None:
        """Ctrl+R：把正在读的这一篇切回未读 / 标已读（与列表屏同一语义）——读到
        一半想回头细看的，不必退回列表再按。主屏同一行的圆点与边栏角标同步。"""
        if self._guard_switching():
            return
        read = self._tui.state.toggle_read(self.item.source, self.item.id)
        feedback.info(self.app, t("main.toast_marked_read" if read else "main.toast_marked_unread"))
        if (main := self._tui.main) is not None:
            main._sync_after_read(self.item)

    def action_favorite(self) -> None:
        """Ctrl+F：收藏/取消正在读的条目（快照防失效，F3 查看）。

        已读到的详情一并存档（见 _archive_doc）：原帖被删 / 下线 / 离线后，
        详情屏回退显示的就是这份存档。"""
        if self._guard_switching():
            return
        fav = self._tui.state.toggle_fav(self.item, self._archive_doc())
        feedback.info(self.app, t("fav.toast_added" if fav else "fav.toast_removed"))

    def _archive_doc(self) -> DetailDoc | None:
        """收藏时随存的详情；None = 本屏没有已加载的详情可存。"""
        return None

    def action_copy_link(self) -> None:
        """Ctrl+Y：复制正在读的条目链接（回答层带楼层直达，同 Ctrl+O 目标）。"""
        if self._guard_switching():
            return
        copy_link(self, self._browser_url())

    # ---- Ctrl+G：正文链接的键盘跟进 ----

    def action_links(self) -> None:
        """Ctrl+G：把正文里的链接列出来选一个在浏览器打开。

        [图片]/[视频]/@提及/原文 这些链接在 Markdown 控件里只能鼠标点（Textual
        的链接是 @click 动作，没有键盘入口）——纯键盘用户跟进不了。链接取自
        屏上已挂载的 Markdown 控件的源文本，按出现顺序、同一地址只列一次。"""
        if self._guard_switching():
            return
        links: list[tuple[str, str]] = []
        seen: set[str] = set()
        for widget in self.query(Markdown):
            for text, href in links_in(widget.source):
                if href not in seen:
                    seen.add(href)
                    links.append((text, href))
        if not links:
            feedback.info(self.app, t("links.empty"))
            return
        self.app.run_worker(self._pick_link(links), group="links")

    async def _pick_link(self, links: list[tuple[str, str]]) -> None:
        href = await self.app.push_screen(LinkPickerScreen(links), wait_for_dismiss=True)
        if href:
            open_link(self, href)

    # ---- 翻页：滚动自动加载（引擎在 ui/scroll_load.py），Ctrl+N 是手动出口 ----

    def action_more(self) -> None:
        if self._guard_switching():
            return
        if self.loader is None:
            # 首载失败（或还在途）时 Ctrl+N = 原地重试：比起 Esc 退出再进，动线不断
            if (left := self.fill.cooling()) > 0:
                # 首载撞的是限流：冷却中按它不立刻重发（那正是对方刚拒绝的请求），只说
                # 还要等多久——到点屏在前台就自己重走首载（见 cooled_down），不必再按键
                feedback.info(self.app, t("feedback.rate_limited_wait", n=math.ceil(left)))
                return
            self.run_worker(self._retry(), group=self._worker_group, exclusive=True)
            return
        # 平时正文自己加载（没铺满视口续拉、滚近底部预取），这个键留作手动出口：
        # 加载失败 / 拉空后停手了按它重试；到头了按它给一声「没有更多」
        self.fill.manual()

    def on_view_scrolled(self, event: ViewScrolled) -> None:
        """正文滚动了（滚轮 / 翻页键 / ↑↓）：视口底边进了预取区就取下一批。
        处理器与主屏同名——两边的滚动容器发的是同一对消息（见 ui/widgets.py）。"""
        self.fill.request(prefetch=True)

    def on_view_resized(self, event: ViewResized) -> None:
        """视口只改了高：按新视口看内容还铺不铺得满。改宽的那次不在这里补——
        整屏重排（防抖在 ReadingScreen.on_resize）收尾时自己请求。"""
        if not event.width:
            self.fill.request()

    def on_screen_resume(self) -> None:
        """回到前台（回答屏 / 弹层退场）：被盖住期间改过尺寸、或当时不在前台
        没补的，这时再看一眼。"""
        self.fill.request(prefetch=True)

    # ---- 滚动加载的宿主契约（引擎只问这几件事，与 FeedFlow 对称）----

    def container(self) -> ReadingBody:
        return self._body_scroll()

    def can_load(self) -> bool:
        return self.loader is not None and self._settled

    def exhausted(self) -> bool:
        return self.loader is None or self._exhausted

    def _note_first_load_failure(self, exc: Exception) -> bool:
        """首载失败是不是限流：是就进冷却并回 True（调用方不再报「加载失败」的错误
        toast——提示在这里给过：请求太频繁，N 秒后自动重试）；不是限流回 False。

        与滚动加载是同一套协议（见 ScrollLoad.rate_limited 与 cooldown_for）：被
        429 拒绝的首载不该被 Ctrl+N 立刻重发一遍——冷却中按键只说还要等多久，
        到点屏在前台就自己重走首载（见 action_more / cooled_down）。"""
        seconds = cooldown_for(exc)
        if seconds is None:
            return False
        self.fill.rate_limited(seconds)
        feedback.info(
            self.app,
            t("feedback.rate_limited", source=self.source.label_text, n=math.ceil(seconds)),
        )
        return True

    def remote_pages(self) -> bool:
        """翻页要不要发请求：一次拿全、内存里切片的 loader（HN / V2EX / RSS /
        Telegram 的楼层与评论）连拉补满不必节流。没声明标记的 loader 按要发请求
        处理——宁可多等，不可多打。"""
        loader = self.loader
        return loader is not None and not getattr(loader, "in_memory", False)

    async def cooled_down(self) -> None:
        """限流冷却结束：尾行换回常规状态（加载预告 / EOF 标记）。整屏重排的半路上
        （_settled）不动——重排自己的渲染会按当前状态挂尾行。

        冷却来自首载（loader 还没有）：屏在前台就自己重走首载——到点自动续上，
        与翻页同一套语义；被盖住时不重试（同 request：没人看着不取），回前台后
        Ctrl+N 照常重试。"""
        if self.loader is None:
            if in_front(self):
                self.run_worker(self._retry(), group=self._worker_group, exclusive=True)
            return
        if self._settled:
            await self._mount_tail()

    def content_height(self) -> int | None:
        """已上屏内容的高度（正文 + 楼层 + 尾行）；量不了给 None。

        子部件全是 0 高 = 刚挂上去还没布局（容器自己有尺寸也算）。不该出现「有的
        量到了、有的天生 0 高」：空正文的 Markdown 不挂（见 body_markdown），所以
        等布局（ScrollLoad.settle）拿「全都量到」当做完的判据在这里成立。"""
        view = self._body_scroll()
        heights = child_heights(view)
        if not view.size.height or (heights and not any(heights)):
            return None  # 容器还没尺寸 / 子部件还没布局
        return sum(heights)

    async def batch_pending(self, *, auto: bool) -> None:
        """一批在途（可能还在等批间隔，见 ScrollLoad._take）：尾行换成加载行——
        滚到底之后立刻有动静，不用对着不动的页面猜是不是卡了。"""
        self._remove_hint()
        if not self.query(".more-loading"):
            await self._body_scroll().mount(
                Label(f"[dim]{t('read.loading_more')}[/dim]", classes="tail-line more-loading")
            )

    async def take_batch(self, *, auto: bool) -> bool:
        """取一批并上屏：loader.load_more → 楼层上屏 → 尾行换成新状态（加载行由
        batch_pending 先挂好了）。返回这批有没有上屏（失败 / 拉空 = False，引擎
        据此停手；撞 429 不算失败——报给引擎进冷却，见 cooldown_for）。"""
        loader = self.loader
        if loader is None:
            return False
        loading = next(iter(self.query(".more-loading")), None)
        try:
            new = await loader.load_more()
        except Exception as exc:
            if loader is not self.loader:
                return False  # 等待期间换目标 / 关屏：loader 是被关掉的，不算加载失败
            self._note_auth_failure(exc)  # 会话失效要记账（Ctrl+U 直给登录框）
            if (seconds := cooldown_for(exc)) is not None:
                # 限流不是「加载失败」：不报错、不停手，冷却这么多秒后自动续上；
                # 尾行换常驻的暂停提示（_mount_tail 按引擎的冷却状态挑）
                self.fill.rate_limited(seconds)
                feedback.info(
                    self.app,
                    t("feedback.rate_limited", source=self.source.label_text, n=math.ceil(seconds)),
                )
            else:
                # 不再静默：失败要告诉用户（否则滚到底没有反馈，误以为卡死）
                feedback.fail(self.app, self.source, exc, action="feedback.action_more_failed")
            new = []
        if loader is not self.loader:
            return False  # 期间换目标/关闭：旧 loader 的迟到结果直接丢弃
        if loading is not None and loading.parent is not None:  # 期间整屏重排过就被清掉了
            loading.remove()
        # 最后一批可能正好取尽：done 当场生效，不再多取一次；
        # 拉空但没到头（网慢/懒加载没触发）不判死，尾行保留预告可再按
        self._exhausted = loader.done
        if new:
            await self._mount_batch(new)
        await self._mount_tail()
        return bool(new)

    def no_more(self) -> None:
        # 常驻尾行之外再给瞬时反馈：按键不无声
        feedback.info(self.app, t("read.no_more_plain", unit=self._unit))

    async def _page_settled(self, *, prefetch: bool = False) -> None:
        """首批 / 重排收尾：内容量完以后按几何补货——没铺满视口就接着拉，直到铺满 /
        到头 / 停手（与主列表同一台引擎）。子类首载成功后调；重排收尾见 _rerender_end。"""
        self._settled = True
        await self.fill.settle()
        self.fill.request(prefetch=prefetch)

    async def _rerender_begin(self) -> None:
        """重排前先等在途的一批落地：半路拆屏，那一批到了没处挂（尾行已被清掉），
        或者重排与它各挂一遍同一批楼层。"""
        self._settled = False
        await self.fill.wait_idle()

    async def _rerender_end(self) -> None:
        # prefetch：阅读位置重排后原样恢复，离底多近照旧看——原先就在预取区里的，
        # 折行一变余量可能不够了
        await self._page_settled(prefetch=True)

    @abstractmethod
    async def _mount_batch(self, new: list[Any]) -> None:
        """把一批新楼层渲染上屏（单次挂载 = 单次布局；序号推进在子类）。"""

    def _tail_widgets(self) -> list[Widget]:
        """尾行该挂什么（整屏渲染与 _mount_tail 共用，只写一份）：限流冷却中 →
        暂停提示（冷却有几十秒，toast 几秒就没了——常驻一行说清为什么停了）；
        到头 → EOF 标记；没到头 → 加载预告。提示类尾行记进 _hint，下一批开取
        时先摘掉（take_batch 开头）。"""
        if self.fill.cooling() > 0:
            self._hint = dim_line(t("read.rate_limited"), classes="tail-line tail-cooldown")
            return [self._hint]
        if self._exhausted:
            return [dim_line(t("read.no_more", unit=self._unit), classes="tail-line tail-eof")]
        self._hint = self._hint_widget()
        return [self._hint]

    async def _mount_tail(self) -> None:
        """尾行状态机（一批收尾 / 冷却结束）：先摘旧行，再按当前状态挂。"""
        self._remove_hint()
        await self._body_scroll().mount(*self._tail_widgets())

    @abstractmethod
    async def _retry(self) -> None:
        """首载失败后的原地重试（重走首载；Ctrl+N 在 loader 为 None 时进来）。"""

    # ---- ←/→ 换目标（换篇 / 换楼层）----

    async def _retarget(self, delta: int, *, unread: bool = False) -> None:
        """换目标的共享机械件：拿目标 → 取消在途（取数与重排）→ 换出旧
        loader → 留着旧内容（压暗）→ 子类 _adopt_target 重走首载。

        屏上有定稿内容时不清屏：先清的话，网络慢的那一两秒里是一片空白，像是
        按键出了事故。旧内容压暗留着，新内容到手由 _replace_body 换上去（中间
        不留空帧）。首载在途 / 失败态没有可留的，照旧清掉。

        沿方向没有目标时不动任何状态，只给反馈（不换屏、不闪黑）。
        unread=True 换的是「下一篇未读」（] / [），目标由 _next_unread_target 给。
        """
        target = self._next_unread_target(delta) if unread else self._next_target(delta)
        if target is None:
            text = self._no_unread_text() if unread else self._no_target_text(delta)
            feedback.info(self.app, text)
            return
        self.workers.cancel_group(self, self._worker_group)
        self.workers.cancel_group(self, "rerender")
        await self._close_page_loader()
        self.fill.reset()  # 新目标：上一篇的停手 / 限流冷却不带过来
        self._exhausted = False
        body = self._body_scroll()
        body.stick_to_end = False  # 贴底跟随是上一篇的
        # 屏上有可留的就留：上一篇定稿了，或者上一次换篇的旧内容还压暗在屏上——
        # 连按两下 ←/→，中间那篇还没到就又被换掉，旧内容照旧留着，不退回空白
        self._switching = self._rendered or self._switching
        if self._switching:
            self._hint = None  # 尾行留在旧内容里一起压暗、一起被换掉
            # 压暗推到下一帧：换内容不用等网络的（回答屏 ←/→）这一帧里就换完了，
            # 压暗一帧都看不见，不必白闪
            body.call_after_refresh(self._dim_stale)
        else:
            self._remove_hint()
            await body.remove_children()
        self._reset_render_state()
        self._rendered = False
        self._settled = False  # 新目标的首载落地前不量几何（见 can_load）
        await self._adopt_target(target)

    def _dim_stale(self) -> None:
        if self._switching:
            self._body_scroll().add_class("switching")

    async def _replace_body(self, widgets: Sequence[Widget]) -> None:
        """换掉正文区的全部内容，中间态不上屏；新内容从头读。首载、换篇、重排
        收尾都走这一条路。

        换内容是三步（旧的让位 → 挂新的 → 摘旧的），任何一步单独上屏都不好看：
        先摘后挂空一帧，先挂后摘有一帧新旧同屏，旧的刚让位而新的还没排版又空一帧。
        整段包在 App.batch_update 里，屏等这三步做完才重绘（Textual 自己的
        ContentSwitcher 换内容也是这一手）；正文部件不带 id，新旧并存时不撞。"""
        body = self._body_scroll()
        stale = list(body.children)
        body.remove_class("switching")
        self._switching = False
        with self.app.batch_update():
            for old in stale:
                old.display = False  # 同步生效：摘除是异步落地的，等不得
            if widgets:
                await body.mount(*widgets)
            await body.remove_children(stale)
            # 滚动位置属于旧内容：不清零的话新内容若比旧内容短，会被钳在它的末尾
            body.scroll_to(y=0, animate=False, immediate=True)

    @abstractmethod
    def _next_target(self, delta: int) -> Any | None:
        """沿 delta 方向拿下一个可读目标（None = 到边，不动状态只反馈）。"""

    @abstractmethod
    def _no_target_text(self, delta: int) -> str:
        """到边反馈文案（前后方向的措辞由子类定）。"""

    def _next_unread_target(self, delta: int) -> Any | None:
        """下一篇未读的目标（] / [）。只有问题屏接：回答层的 ] / [ 是换楼层。"""
        return None

    def _no_unread_text(self) -> str:
        return t("main.no_unread")

    @abstractmethod
    async def _adopt_target(self, target: Any) -> None:
        """收下新目标：更新屏内字段并重走首载（网络请求 / 同步渲染差异在子类）。"""

    @property
    @abstractmethod
    def _unit(self) -> str:
        """翻页对象的单位词（楼层/评论词，读源词汇表）。"""

    # ---- 共享小件 ----

    async def _close_page_loader(self) -> None:
        """换出并关闭本屏翻页 loader（幂等；swap-out + close 惯用法唯一实现）。"""
        loader, self.loader = self.loader, None
        if loader is not None:
            await loader.close()

    async def _close_loader(self) -> None:
        await self._close_page_loader()  # 卸载清理 = 换出并关掉翻页 loader

    def action_open_browser(self) -> None:
        if self._guard_switching():
            return
        open_link(self, self._browser_url())

    def _browser_url(self) -> str:
        """Ctrl+O 的目标：缺省当前条目；回答屏覆写带楼层直达链接。"""
        return self.item.url

    def _md_width(self, indent: int = 0) -> int:
        """正文折行宽（折行算术与 CSS 常量的对应关系集中在 ui/layout.py）。"""
        return max(md_body_width(self._body_scroll().region.width) - indent, 20)

    def _relabel_bindings(self, labels: dict[str, str], *, hide: str = "") -> None:
        """类级占位键位文案换源词汇表；hide 指定的键整体隐藏（保留绑定，
        误按仍有反馈路径，只是 Footer 不预告）。"""
        for key, label in labels.items():
            self._bindings.key_to_bindings[key] = [
                dataclasses.replace(b, description=label, show=b.show and key != hide)
                for b in self._bindings.key_to_bindings.get(key, [])
            ]
