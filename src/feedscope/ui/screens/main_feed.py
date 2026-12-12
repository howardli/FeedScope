"""主屏的取数上屏协作者：刷新 / 加载更多（Ctrl+N 与滚动自动补货）/ 整批上屏 / 换行集。

从 MainScreen 抽出（仿 ui/account.AccountFlow 的「一个宿主、一份动线」）：屏只留
「何时触发」（键位、切站切流、滚动与 resize 消息），「怎么取、怎么画」在这里。

状态归属（主屏四层继承链 + 两个协作者，各管一摊，见 ui/screens/__init__.py）：
- 本对象独占取数族的渲染状态：当前流 loader（持有活页签，切流/退出要 close）、
  本批「新」计数、三列宽度（元信息 / 源名 / 时间）、状态行文本、首屏攒批
- 行集的原料 items 与过滤态归 MainReadScreen（行集是它的职责）；当前位置归
  MainSetupScreen；两侧导航的重建与边栏刷新仍是 MainScreen 的渲染钩子
- 本对象经 screen 访问以上各件，自己不持有第二份行集或位置

滚动补货的机械件（要不要补、连拉几批、何时停手）在 ui/scroll_load.ScrollLoad，
与阅读屏的楼层 / 评论是同一台引擎；本对象只当宿主——回答几个状态问题、取一批、
上屏。屏在滚动、光标移动、视口改尺寸、重排收尾、回到前台时经 fill.request 请求，
取数与上屏和 Ctrl+N 走同一条路。

首屏是另一回事：刷新后新内容没铺满视口就先静默连取，攒够再一次上屏
（_first_screen）——小页源（知乎推荐一次 10 条）一批批画上去，是「缓存先画着
满屏 → 首批到达缩成小半屏 → 再一截截长回来」。

列表是虚拟列表（ui/virtual_list.py）：行是数据不是部件，换行集（paint /
rebuild_rows）同步完成，没有「挂一半」的中间态；行高即知即得，引擎量几何不必等布局。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import TYPE_CHECKING

from feedscope.core import feed_cache
from feedscope.core.errors import LoginRequired
from feedscope.core.i18n import t
from feedscope.core.loaders import FeedLoader
from feedscope.core.models import FeedItem
from feedscope.core.source import Source
from feedscope.ui import feedback
from feedscope.ui.layout import score_col_width, tag_col_width, time_col_width
from feedscope.ui.list_render import Columns, Row, make_rows
from feedscope.ui.scroll_load import ScrollLoad, cooldown_for, in_front
from feedscope.ui.widgets import FeedListView

if TYPE_CHECKING:  # 仅注解用：运行时 main.py 导入本模块
    from feedscope.ui.screens.main import MainScreen

logger = logging.getLogger(__name__)


class FeedFlow:
    """主屏的取数上屏协作者（一个屏一份；由 MainSetupScreen.__init__ 创建）。"""

    def __init__(self, screen: MainScreen) -> None:
        self.screen = screen
        self.loader: FeedLoader | None = None  # 持有活页签，切流/退出前要 close
        # 本批「新抓到」的条目数（note_fetched 返回集的长度）：只喂顶部状态行
        # 的「N 新」计数。行首圆点不看它——未读是持久态，直到打开才消失
        # （传统阅读器语义；「新」是瞬态信息，归状态行）
        self.new_count = 0
        # 三列宽（随当前批内容自适应，见 ui/layout.py 的 score_col_width 等）：
        # 元信息列、源名列（聚合流标订阅/频道名，单源流 0 不占列）、时间列
        # （批内有 published 才成列，无时间的源 0）。首渲染前是占位值
        self.columns = Columns()
        # 状态行（Header 副标题）以这一份为准：写进 Header 的都先记在这。详情 /
        # 弹层在前台时只记不写——Header 是全局的，写了就盖掉人家刚写的标题
        self.status: str | None = None
        # 当前 loader 属于哪个 (源, 流)：补货只认屏上这个流的 loader（见 _loader_current）
        self._feed: tuple[str, str] | None = None
        # 滚动补货协作者：在途标记、停手标记、连拉循环都在它那里
        self.fill = ScrollLoad(self, screen, group="more")
        # 首屏攒批中（见 _first_screen）：引擎取到的批只进 loader、不上屏，
        # content_height 报的是「新内容上屏后有多高」的估计
        self._staging = False
        # 攒批的最后一批失败 / 被限流：新内容上屏时状态行写这一条（入参是新条数）
        # 而不是计数——当时屏上还是旧内容，条数不对，而且马上要被上屏盖掉
        self._staged_status: Callable[[int], str] | None = None

    def _view(self) -> FeedListView:
        return self.screen.query_one("#feed", FeedListView)

    def _columns(self, items: list[FeedItem], source: Source | None = None) -> Columns:
        """一批条目的三列宽。"""
        return Columns(
            meta=score_col_width(source or self.screen.current_source, items),
            tag=tag_col_width(items),
            time=time_col_width(items),
        )

    def make_rows(self, items: list[FeedItem]) -> list[Row]:
        """条目 -> 行数据（源与已读态取主屏当前的）：首画 / 增量追加 / 过滤态重排
        三条路同一副口径。"""
        screen = self.screen
        return make_rows(items, lambda _it: screen.current_source, unread=screen._is_unread)

    # ---- 状态行 ----

    def _set_status(self, text: str) -> None:
        """记下并写状态行；主屏不在前台时只记（回前台时 sync_status 写回）。"""
        self.status = text
        if in_front(self.screen):
            self.screen.app.sub_title = text

    def sync_status(self) -> None:
        """把记账的状态行写回 Header，与屏上不一致才写。

        两个时机：主屏回到前台（盖在上面的屏退场时会把进屏前的旧状态行恢复
        回来），以及在前台时状态行被别人改了（见 MainScreen._keep_status）。"""
        if self.status is None or not in_front(self.screen):
            return
        if self.screen.app.sub_title != self.status:
            self.screen.app.sub_title = self.status

    async def release_loader(self) -> None:
        """关掉当前流 loader 持有的活页签并复位（切流/登录前让出资源）。"""
        self._feed = None
        if self.loader is not None:
            await self.loader.close()
            self.loader = None

    def _loader_current(self) -> bool:
        """当前 loader 还属于屏上这个 (源, 流) 吗。

        F2 改启用集到刷新之间有一个窗口：sources / source_idx 已经换新，旧 loader
        还没释放。这时补货会拿旧流的数据记到新流名下（缓存写错）；全部停用时连
        当前源都没有，取 current_source 直接崩。"""
        feed = self._feed
        return (
            feed is not None
            and bool(self.screen.sources)
            and feed == (self.screen.current_source.source_id, self.screen.current_feed)
        )

    # ---- 刷新（当前流的首批：缓存先画 → 抓取定稿）----

    async def refresh(self) -> None:
        """刷新当前流：关掉旧 loader → 缓存先画（离线兜底）→ 抓首批（没铺满视口先
        静默攒够）→ 一次定稿上屏。

        未登录走账号动线（弹登录框）、其他失败保留缓存行并报错，都不清屏。"""
        await self.release_loader()  # 切流前关掉旧页签（await 完成再继续）
        if not self.screen.sources:  # 全部停用：常驻空态指路（F2 再开），不退出
            view = self._view()
            view.clear()
            self.screen.items = []
            self._set_status("")
            self.screen.show_empty(t("main.empty_no_sources"))
            return
        source = self.screen.current_source

        open_coro = source.open_feed(self.screen.current_feed)

        # Header 副标题 = 状态行（站点/信息流位置由 tab 条与边栏承担）；纯文本
        # 不写 markup（Header 的 Content 解析行为不确定）
        self._set_status(t("read.loading"))
        view = self._view()
        view.clear()
        self.screen.items = []
        # 离线兜底先画缓存：重启秒开、断网可翻（详情自带正文的 RSS/Telegram
        # 离线也能读）；刷新成功整批替换，失败/未登录保留缓存不清屏。缓存
        # 内容在抓取时已登记过已见，不是「新」——快照清空
        cached = feed_cache.load(source.source_id, self.screen.current_feed)
        if cached:
            self.new_count = 0
            self.paint(cached, source, t("main.status_cached", n=len(cached)))
        else:
            # 没有缓存：列表区亮一行「加载中…」。首屏攒批要取好几批，只有 Header 那行
            # 状态在动的话，中间这块空白像是卡住了；顺带换掉上一次留下的失败 / 空态提示
            self.screen.show_empty(t("read.loading"))
        try:
            loader = await open_coro
        except LoginRequired as exc:
            if not self.screen.items:
                self._set_status(t("main.status_signed_out"))
            hint = t("main.hint_login", error=exc)
            if not self.screen.items:
                self.screen.show_empty(str(exc))  # 先按原始消息占位（弹框期间屏不空）
            # 撞墙即给入口：记失效 + 未拒绝过才弹框（动线收口在 AccountFlow；
            # 拒绝过的留常驻提示——hint 带登录入口，不再被追问打断）
            prompted = await self.screen._tui.accounts.maybe_prompt(source, hint)
            if not prompted and not self.screen.items:
                self.screen.show_empty(hint)
            return
        except Exception as exc:
            # 缓存行保留（有内容时不清屏不亮空态）：断网/改版时旧内容仍可翻
            logger.warning(
                "刷新失败 source=%s feed=%s", source.source_id, self.screen.current_feed,
                exc_info=True,
            )
            self._set_status(t("read.status_failed"))
            feedback.fail(self.screen, source, exc)
            if not self.screen.items:
                self.screen.show_empty(
                    t("main.empty_load_failed", text=feedback.failure_text(source, exc))
                )
            return

        self.loader = loader
        self._feed = (source.source_id, self.screen.current_feed)  # 补货只认这个流的 loader
        self.fill.reset()  # 新 loader：上一个流的失败 / 拉空 / 限流冷却不带到这个流
        await self._first_screen()  # 没铺满视口先静默攒够，再一次上屏
        # 先定格「新」计数（渲染不依赖它，但状态行要）+ 整流重数未读角标，再重写缓存
        state = self.screen._tui.state
        self.new_count = len(
            state.note_fetched(loader.items, self.screen.current_feed, recount=True)
        )
        feed_cache.save(source.source_id, self.screen.current_feed, loader.items)
        # 这是抓取成功后的定稿上屏（settle）。状态行走 count_text（含新计数）；攒批的
        # 最后一批失败 / 被限流时写那一条，否则会被计数盖掉
        failed = self._staged_status
        note = failed(len(loader.items)) if failed is not None else None
        self.paint(loader.items, source, note, settle=True)
        self.screen._refresh_sidebar()
        self.fill.request()  # 估计有偏差 / 攒批中途停手：上屏后按实测几何再看一眼

    async def _first_screen(self) -> None:
        """首屏攒批：新内容没铺满视口就先静默连取，攒够再一次上屏。

        取与画能分开，是因为行高不挂载就算得准（列表按放进后的宽把新内容的行折一遍，
        VirtualList.measure，与上屏后是同一次折行）：攒批期间引擎问到的高度是「新内容
        上屏后有多高」，取到的批只进 loader（见 content_height 与 take_batch 的
        _staging 分支）。请求的批数、节奏与从前一样，变的只是屏上多了一次干净的
        替换，状态行也不再跟着「加载更多…」来回翻。

        就在刷新这一轮里跑，不另起 worker：刷新被取消（又切流 / F5）时攒批跟着作废。
        失败 / 拉空的停手、429 的冷却都是引擎原本的那一套，新内容上屏后照常生效。"""
        self._staging, self._staged_status = True, None
        try:
            # load 开头不看几何（平时由 request 把关）：这里自己判，铺满了就一批不取
            if self.fill.needs():
                await self.fill.load(auto=True)
        finally:
            self._staging = False

    # ---- 整批上屏 ----

    def paint(
        self, items: list[FeedItem], source: Source, sub: str | None = None, *, settle: bool = False
    ) -> None:
        """整批换行集（缓存先画与刷新成功共用一条路径）：置行集原料 → 定列宽 → 换行
        → 光标落位 → 收空态。

        sub 缺省在置完行集原料后自算（count_text 读它）——调用方传进来的实参
        会在赋值前求值，缓存态的「刷新中」文案走显式入参。行画的是行集
        _shown()（F4 过滤态 = 未读子集），全量原料 items 不动。

        settle = 抓取成功后的定稿上屏：续读目标在这一轮用掉（见 ResumeTracker.index_in）；
        缓存先画那一轮不算数——缓存可能比定稿旧，目标条目要等定稿才找得到。
        """
        view = self._view()
        self.screen.items = items
        self.columns = self._columns(items, source)  # 列宽按本批最长内容定
        shown = self.screen._shown()
        cursor: int | None = None
        if shown:
            # 续读位置：上次停下的那条还在行集里就选中它；没有目标 / 已不在 = 第一条
            cursor = self.screen.resume.index_in(shown, settle=settle) or 0
            self.screen._hide_empty()
        elif self.screen.items:
            self.screen.show_empty(self.screen._empty_hint())  # 有数据但被过滤光：指路去关过滤
        else:
            self.screen.show_empty(t("main.empty_no_content"))
        view.set_rows(self.make_rows(shown), index=cursor, columns=self.columns)
        self._set_status(sub if sub is not None else self.count_text())

    def count_text(self) -> str:
        """状态行计数文案：本批有「新」带新计数（刷新 / 加载更多 / 重排共用）。"""
        n = len(self.screen._shown())
        return (
            t("main.status_with_new", n=n, new=self.new_count)
            if self.new_count
            else t("main.status_count", n=n)
        )

    # ---- 滚动加载的宿主契约（引擎在 ui/scroll_load.py，判据在 ui/layout.py）----

    def container(self) -> FeedListView:
        return self._view()

    def can_load(self) -> bool:
        return self._loader_current()

    def exhausted(self) -> bool:
        return self.loader is None or self.loader.done

    async def batch_pending(self, *, auto: bool) -> None:
        """一批在途（可能还在等批间隔，见 ScrollLoad._take）：列表屏的加载更多没有
        独立加载行，进行中 / 结果都落在常驻状态行——Cloudflare 顶跳最长能到数十秒，
        没有进行中提示会像按键失灵。

        自动补货只在用户真贴着底在等时才写（见 _waiting_at_end）：刚进预取区、下面
        还有一屏可读的时候，状态行在「加载更多…」和计数之间来回翻只显得页面在闪。"""
        if self._staging:
            return  # 首屏攒批：状态行停在「加载中…」/「缓存 N 条 · 刷新中…」
        self._loading_status(auto)

    def _loading_status(self, auto: bool) -> None:
        """进行中写进状态行（规则见 batch_pending）。两处调：一批排队时，和真发出去
        时——排队时还没贴到底、等间隔的这一秒多里滚到了底的话，后者补上。"""
        if not auto or self._waiting_at_end():
            self._set_status(t("main.status_more_loading", n=len(self.screen.items)))

    def remote_pages(self) -> bool:
        """翻页要不要发请求：内存切片的 loader（一次拿全、翻页不发请求的源）连拉
        补满也就不必节流。没声明标记的 loader 按要发请求处理——宁可多等，不可多打。"""
        loader = self.loader
        return loader is not None and not getattr(loader, "in_memory", False)

    async def cooled_down(self) -> None:
        """限流冷却结束：状态行还挂着「自动加载暂停」就换回计数。其间刷新 / 重排 /
        到头提示写过状态行了的，不抢人家的话。"""
        marker = t("main.status_rate_limited", n=len(self.screen.items))
        if self.status == marker:
            self._set_status(self.count_text())

    def content_height(self) -> int | None:
        """已上屏内容的高度；量不了给 None。

        行高是算出来的（VirtualList.content_height），行集一换就作数——没有「挂一半」
        的中间态可错认成「没铺满」。首布局前（容器还没有高）量不了，也不补。

        首屏攒批期间屏上还是旧内容，要等新内容攒够才换：这时报新内容上屏后会有
        多高（_staged_height）。"""
        if self._staging:
            loader = self.loader
            return self._staged_height(loader.items) if loader is not None else None
        view = self._view()
        return view.content_height if view.size.height else None

    async def take_batch(self, *, auto: bool) -> bool:
        """取一批并上屏；返回这批有没有行进屏（没有 = 自动补货就此停手）。

        没取到、或这批一条行都没进屏都返回 False。后者是全被 F4 / 标题过滤掉了：
        再拉多半还是进不来，留着这一次请求等下一次滚动 / 按键再说。按行集（数据）
        比前后——上屏是同步的，取完就是定稿。"""
        loader = self.loader
        if loader is None:
            return False
        if self._staging:
            return bool(await self._load_batch(loader))  # 首屏攒批：只取不画
        shown = len(self._view().rows)
        new = await self._fetch_batch(loader, auto=auto)
        if not new:
            return False
        self._append(new)
        return len(self._view().rows) != shown

    def no_more(self) -> None:
        """到头后按 Ctrl+N：常驻状态行 + 瞬时 toast 两种都给（按键不无声）。"""
        self._set_status(t("main.status_no_more", n=len(self.screen.items)))
        feedback.info(self.screen, t("main.toast_no_more"))

    async def _fetch_batch(self, loader: FeedLoader, *, auto: bool) -> list[FeedItem]:
        """取一批、登记（新计数 / 角标 / 缓存），返回新条目；失败或拉空返回空表。

        auto = 自动补货：拉空不出声——滚到底本来就没有预告，「没有更多」留给
        按键的那一下；失败照常提示，否则列表悄悄停住像是卡死。两种情况都让引擎
        停手（take_batch 返回 False），Ctrl+N / F5 再给机会。"""
        screen = self.screen
        self._loading_status(auto)
        new = await self._load_batch(loader)
        if new is None:
            return []  # 失败：状态行 / toast / 冷却都已就位，不走下面「拉空」那套
        if loader is not self.loader:
            return []  # 期间切流/刷新：旧 loader 的迟到结果不能混进新列表
        source = screen.current_source
        if not new:
            if auto:
                self._set_status(self.count_text())  # 出声留给按键：状态行照旧计数，不 toast
            elif loader.done:  # 按键不无声；常驻状态行 + 瞬时 toast 两种都给
                self._set_status(t("main.status_no_more", n=len(screen.items)))
                feedback.info(screen, t("main.toast_no_more"))
            else:
                self._set_status(t("main.status_no_new", n=len(screen.items)))
                feedback.info(screen, t("main.toast_no_new_retry"))
            return []
        screen.items = loader.items
        # 新批次的首见数累进「新」计数与角标（不重数整流——批是局部的），缓存重写；
        # store 计数变了但部件不会自己动——边栏角标要跟着刷新（漏了这里会停在旧值）
        self.new_count += len(screen._tui.state.note_fetched(new, screen.current_feed))
        feed_cache.save(source.source_id, screen.current_feed, screen.items)
        screen._refresh_sidebar()
        return new

    async def _load_batch(self, loader: FeedLoader) -> list[FeedItem] | None:
        """只管取一批，返回新条目；拉空返回空表；失败返回 None——反馈已经给过
        （限流 → 冷却 + 提示；会话失效记账；其余报「加载更多失败」），调用方认出
        None 就直接收尾，不能再当「拉空」处理（那会把刚写的失败 / 暂停提示盖掉）。
        登记与上屏归调用方：首屏攒批（只取不画）与滚动补货共用这一份。"""
        screen = self.screen
        source = screen.current_source
        try:
            return await loader.load_more()
        except Exception as exc:
            logger.warning(
                "加载更多失败 source=%s feed=%s", source.source_id, screen.current_feed,
                exc_info=True,
            )
            seconds = cooldown_for(exc) if loader is self.loader else None
            if seconds is not None:
                # 限流不是「加载失败」：不报错、不停手——冷却这么多秒，到点自动续上
                # （引擎记冷却；期间 Ctrl+N 排到到点，那正是对方刚拒绝的请求）。
                # 旧 loader 的迟到 429 不算这个流的，走下面的常规失败提示
                self.fill.rate_limited(seconds)
                feedback.info(
                    screen,
                    t("feedback.rate_limited", source=source.label_text, n=math.ceil(seconds)),
                )
                self._settle_status(lambda n: t("main.status_rate_limited", n=n))
                return None
            self._settle_status(lambda n: t("main.status_more_failed", n=n))
            if isinstance(exc, LoginRequired):
                screen._tui.accounts.mark_stale(source)  # 会话失效记账
            feedback.fail(screen, source, exc, action="feedback.action_more_failed")
            return None

    def _settle_status(self, make: Callable[[int], str]) -> None:
        """失败 / 限流的状态行：平时当场写（n = 屏上条数）；首屏攒批中先记着，
        等新内容上屏时再写（见 _first_screen）。"""
        if self._staging:
            self._staged_status = make
        else:
            self._set_status(make(len(self.screen.items)))

    def _waiting_at_end(self) -> bool:
        """用户是不是真在等下一批：视口底边已经贴到已加载内容的底部（内容铺不满
        视口时恒真）。几何量不了按在等处理——宁可多提示一次，不可像卡死。"""
        view = self._view()
        content = self.content_height()
        return content is None or view.scroll_y + view.size.height >= content

    def _staged_height(self, items: list[FeedItem]) -> int:
        """还没上屏的这批条目画出来有多高：列宽按这批内容取（与 paint 同一套），
        折行交给列表量（VirtualList.measure）——与上屏后逐行同高。"""
        return self._view().measure(self.make_rows(items), self._columns(items))

    def _append(self, new: list[FeedItem]) -> None:
        """把新批次接在列表后面：列宽没变且没开过滤就追加行，否则整表重排。

        后者是新批次带来更长的元信息 / 源名 / 成列时间（列变宽，标题要重折），或
        过滤态下行集重算——F4 与 / 都在：行集 = 全量与新过滤词的 AND，直接追加
        未过滤的行会让行与 current_item() / 圆点按行集的寻址从此错位。重排走
        keep_view：用户可能正滚在底下，不能被拽回光标行。"""
        columns = self._columns(self.screen.items)
        if (
            columns == self.columns
            and not self.screen._unread_only
            and self.screen._title_filter is None
        ):
            self._view().add_rows(self.make_rows(new))
        else:
            self.rebuild_rows(keep_view=True)
        self.screen._hide_empty()
        self._set_status(self.count_text())

    # ---- 按过滤态重排 ----

    def rebuild_rows(self, *, keep_view: bool = False) -> None:
        """按当前过滤态重排列表（行集 = _shown；只换行，不重新抓取）。

        keep_view = 追加触发的重排，把视口还回原位（顶上那一行还在顶上）。平时重排
        把光标行滚进视口——F4 / 过滤词变化时要的正是这个（选中行得看得见）；但
        用户滚到底下、选中行早就在视口上方时，一批新行进来就被拽回光标行，等于
        滚动被劫持。

        同步完成：行不是部件，换行集没有挂一半的中间态，不必与在途的刷新互相
        让路（从前的排他 worker 组为此而设）。收尾请求一次补货：过滤掉的行会让
        视口空出来。"""
        if not self.screen.items:
            return
        view = self._view()
        shown = self.screen._shown()
        self.columns = self._columns(self.screen.items)
        anchor = view.top_row if keep_view else None
        view.set_rows(self.make_rows(shown), index=view.index, columns=self.columns, anchor=anchor)
        if shown:
            self.screen._hide_empty()
        else:
            self.screen.show_empty(self.screen._empty_hint())
        self._set_status(self.count_text())
        self.fill.request()
