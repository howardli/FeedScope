"""滚动加载协作者 ScrollLoad：主列表与阅读屏共用的「量几何 → 判定 → 取一批 → 连拉到铺满」。

此前只有主列表自己补货（逻辑长在 FeedFlow 里），详情屏的楼层与回答屏的评论
仍靠 Ctrl+N 一批批翻。三处要的是同一件事，收成一个对象：宿主只回答「取一批
并上屏」和几个状态问题（LoadHost 契约），什么时候取、取到什么时候停全在这里。

- 判定只有一处（layout.needs_more）：不超过一屏就补到超过一屏，除非本来就没那么
  多——正好铺满也算没铺满（视口滚不动，滚动触发不了预取）；用户往下走、视口
  底边进了离底一屏的预取区也补
- 一轮（load）= 取一批，等它量完再判，还差就接着取，直到不差 / 到头 / 停手 /
  到轮数上限。手动 Ctrl+N（manual）与滚动等自动触发（request）是同一条路，
  只差宿主在拉空时出不出声。一轮在途时到的预取触发不丢（记一笔，在途那轮收尾
  的那次判定按预取量）
- 自动补货在一批没进展之后停手（失败 / 拉空 / 一批全被过滤）：滚轮一格一个
  请求地敲一个坏掉的源毫无意义。手动按键、换 loader、换行集时重新上膛（resume）
- 布局时序：刚挂上去的子部件要过一次布局才有高度，紧接着量会把它们当成 0 高。
  settle 排在容器自己的消息队列里等，量到两轮一样再继续

节流与限流（自动加载既不给人手添乱，也不给对方站点添乱）：
- 相邻两批自动请求至少隔 AUTO_BATCH_INTERVAL 秒：触发的那一批立刻发，连拉、
  紧接着的再触发才等——按住 End、内容短连拉补满，都不会比人手动翻页更快。
  手动 Ctrl+N 不受限；翻页不发请求的 loader（in_memory）也不受限。等间隔的这一段
  算在途：取一批之前先调宿主的 batch_pending 把「加载中」亮起来，滚到底立刻有动静
- 一批撞上 429（宿主在 take_batch 里判，时长见 cooldown_for）→ 冷却：自动加载停
  这么多秒，到点自己续上（用户还在底部附近就不用按键）；冷却中按 Ctrl+N 不
  立刻重试（那正是对方刚拒绝的），排到到点——到点时屏已被别的屏盖住就不执行
  （同 request：没人看着的列表不取，回前台的 ScreenResume 会再请求）
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import TYPE_CHECKING, Any, Protocol

from textual.app import ScreenStackError
from textual.containers import ScrollableContainer
from textual.screen import Screen
from textual.widget import Widget
from textual.worker import WorkType

from feedscope.core.errors import SourceError
from feedscope.core.i18n import t
from feedscope.ui import feedback
from feedscope.ui.layout import needs_more
from feedscope.ui.virtual_list import VirtualList

if TYPE_CHECKING:
    from textual.timer import Timer

# 一轮最多连拉几批。正常源一批就够铺满，连拉只出现在小页源（知乎推荐一次 10 条、
# 楼层一页 15 条）配大终端；封顶防的是「一批只来一两条、又永远不到头」的源把
# 补货变成一串请求——到顶就停，下一次滚动 / 按键再续
_MAX_ROUNDS = 10

# 等内容量到高度最多排几轮（见 ScrollLoad.settle）；到顶还没稳就按量不了处理，不卡在这里
_LAYOUT_WAIT_ROUNDS = 50

# settle 的前几轮坚持「子部件全都量到高度」——这是布局确实做完了的强信号；
# 过了这几轮还有 0 高的，就当它本来就是 0 高，退回只看「两轮量到一样」
_STRICT_ROUNDS = 6

# 相邻两批自动请求的最小间隔（秒）。人读一屏内容要好几秒，预取又提前一屏发起，
# 所以正常阅读完全感觉不到；它压的是两种比人手还快的情况——按住 End / PgDn 连
# 触发，和内容短、终端高时的连拉补满。1.5 秒取的是「知乎 / X 这类严的站点也
# 不会当成异常」与「终端很高时首屏几秒内补满」之间的折中
AUTO_BATCH_INTERVAL = 1.5

# 撞上 429 之后的冷却时长（秒）：响应没给 Retry-After 时用它。几十秒是各站限流
# 窗口最常见的下限——等得比它短，重试多半还是 429
RATE_LIMIT_COOLDOWN = 30.0

# Retry-After 的夹取范围：对方给得太短（1 秒）等于没冷却，给得离谱（一小时）
# 又不该让加载功能瘫掉
_COOLDOWN_MIN = 5.0
_COOLDOWN_MAX = 600.0


class LoadHost(Protocol):
    """宿主契约：引擎只问这几件事，取数与上屏的差异全留在宿主。"""

    def container(self) -> ScrollableContainer:
        """滚动容器（量几何、等布局的对象）。"""

    def can_load(self) -> bool:
        """此刻能不能取下一批：loader 还属于屏上这个流 / 这一篇，且屏没在重排。"""

    def exhausted(self) -> bool:
        """到头了：再取也没有（loader 已给完，或首载失败根本没有 loader）。"""

    def remote_pages(self) -> bool:
        """翻页要不要发请求（内存切片的 loader 不用：连拉也就不必节流）。"""

    def content_height(self) -> int | None:
        """已上屏内容此刻的高度；量不了（容器没尺寸、子部件还没布局）给 None。

        也可以是还没上屏的内容的估计高度：主屏首屏攒批时新内容攒够一屏才上屏，
        引擎据此判断攒够没有；上屏之后宿主自己再让引擎按实测几何看一眼。"""

    async def batch_pending(self, *, auto: bool) -> None:
        """一批在途了，但可能还要等批间隔才发得出去：宿主把「加载中」亮起来。

        排在等间隔之前而不是 take_batch 里——否则滚到底之后先愣一秒多才有动静，
        像是没反应。auto 与 take_batch 同义。"""

    async def take_batch(self, *, auto: bool) -> bool:
        """取一批并上屏。auto = 没人按键（拉空不出声）；返回这批有没有让内容
        变多——没有即视为没进展，自动补货就此停手。

        撞上限流（429，见 cooldown_for）要在这一批里调 rate_limited：那一批不算
        「没进展」，冷却到点自动补货自己续上。"""

    def no_more(self) -> None:
        """到头后按 Ctrl+N 的反馈（按键不无声）。"""

    async def cooled_down(self) -> None:
        """限流冷却结束（宿主把「冷却中」的常驻提示撤掉；没有就空实现）。"""


def child_heights(view: Widget) -> list[int]:
    """滚动容器里子部件的外高（含边框与内边距；滚动条不算子部件）。

    阅读屏的 content_height 与引擎的 settle 从这里量：和就是已上屏内容的高度。
    主列表是自绘的虚拟列表，行高算出来就有（VirtualList.content_height），不走这里。"""
    return [child.outer_size.height for child in view.children]


def in_front(widget: Widget) -> bool:
    """widget 在不在前台（屏栈顶）。不能用 Screen.is_current：盖在上面的屏背景不
    实心时，它对被盖住的屏也为真（Textual 把底下仍看得见的屏算作「当前」）。"""
    try:
        return widget.app.screen is widget
    except ScreenStackError:
        return False  # 收尾期：屏栈已清空


def cooldown_for(exc: Exception) -> float | None:
    """这一批是不是撞上了限流：是就给出该冷却多少秒，不是给 None。

    只看结构化 status（消息文本不参与，约定见 core.errors.SourceError）。429 带
    Retry-After 就按它，夹在 [_COOLDOWN_MIN, _COOLDOWN_MAX] 里；没带用固定的
    RATE_LIMIT_COOLDOWN。"""
    if not isinstance(exc, SourceError) or exc.status != 429:
        return None
    if exc.retry_after is None:
        return RATE_LIMIT_COOLDOWN
    return min(max(exc.retry_after, _COOLDOWN_MIN), _COOLDOWN_MAX)


class ScrollLoad:
    """一个滚动容器一份，由宿主在 __init__ 里创建。

    owner = worker 挂在谁名下、前台判定看谁（宿主屏）；group = 这些 worker 的组名
    （宿主换目标时整组取消，在途的一轮跟着作废）。owner 为 None 只在不起 worker
    的单元测试里出现（只验判定）。
    """

    def __init__(self, host: LoadHost, owner: Screen[Any] | None, *, group: str) -> None:
        self._host = host
        self._owner = owner
        self._group = group
        # 在途的一轮。同一时刻只有一轮（request / manual / load 开头都看着它），记身份
        # 是为了收尾时只清自己立的那一个——被判废的协程迟到进 finally 也不误伤
        self._run: object | None = None
        self._idle = asyncio.Event()  # 没有在途的一轮时置位（wait_idle 等它）
        self._idle.set()
        # 自动补货停手（一批没进展之后）；见 resume
        self._halted = False
        # 在途时有人按了 Ctrl+N：这一轮跑完接着取一批（不打断在途的，见 manual）
        self._queued = False
        # 上一批发起的时刻（手动也算：自动批要跟它拉开间隔）
        self._last_batch_at: float | None = None
        # 在途时到的预取触发（见 request）：在途那轮是按它自己被触发时的判据续拉的
        # （首屏攒批不带预取语义），这次的预取语义记下来让它收尾的那次判定照办
        self._pending_prefetch = False
        # 限流冷却到点时刻（time.monotonic）；冷却中的 Ctrl+N 排到到点
        self._cool_until = 0.0
        # 到点回调与这次冷却的身份：换 loader / 又被限一轮之后，旧回调迟到了凭它作废
        self._cool_timer: Timer | None = None
        self._cool_token: object | None = None
        self._cool_manual = False

    @property
    def busy(self) -> bool:
        """有一轮在途。"""
        return self._run is not None

    @property
    def halted(self) -> bool:
        """自动补货已停手（失败 / 拉空 / 一批没进屏），等 Ctrl+N 或 resume。"""
        return self._halted

    def cooling(self) -> float:
        """限流冷却还剩几秒；不在冷却中为 0。"""
        return max(0.0, self._cool_until - time.monotonic())

    # ---- 触发 ----

    def request(self, *, prefetch: bool = False) -> None:
        """请求补货：视口没铺满（或 prefetch 时底边进了预取区）且还拉得到，就起一轮。

        宿主在滚动、光标移动、视口改尺寸、上屏收尾时调。在途的一轮每批过后自己
        会再量，这里不重复起——但它是按触发它的那次的判据量的（首屏攒批不带预取
        语义）：这次是预取触发的就记一笔，让在途那轮收尾的那次判定按预取量，不然
        用户停在预取区里却没有东西在加载，要等下一次滚动才动。停手、冷却中、不在
        前台时不补：盖在上面的屏退场时（ScreenResume）会再请求，而且此刻上屏会
        打扰人家刚写的标题 / 尾行。"""
        if self._run is not None:
            self._pending_prefetch = self._pending_prefetch or prefetch
            return
        if self._owner is None or self._halted or self.cooling() > 0 or not self._host.can_load():
            return
        if self._host.exhausted() or not in_front(self._owner):
            return
        if self.needs(prefetch):
            self._start(auto=True, prefetch=prefetch)

    def manual(self, *, prefetch: bool = False) -> None:
        """手动一批（Ctrl+N）：平时用不上，留作自动补货之外的手动出口。

        在途的一轮就是在取同一批——不打断重来（取消一次正在落地的取数，那一批
        会拿到了却没上屏），记一笔，这一轮跑完接着取。冷却中按它不立刻重试：
        那正是对方刚拒绝的请求，记下排到到点。到头了让宿主出个声。首载失败还
        没有 loader 的重试不归这里，宿主自己分派。

        prefetch = 这一批之后的续拉按预取语义：冷却到点补上的那一下用它——按它的
        人本来就停在预取区里，补完这一批该接着往下续，与没人按键时续到一样远。"""
        if not self._host.can_load():
            return
        if self._run is not None:
            self._queued = True
            return
        left = self.cooling()
        if left > 0:
            self._cool_manual = True
            self._notify_cooling(left)
            return
        if self._host.exhausted():
            self._host.no_more()
            return
        self._start(auto=False, prefetch=prefetch)

    def resume(self) -> None:
        """重新允许自动补货：行集变了（F4 / 标题过滤词）——上一轮「没进展」的
        停手理由对新的行集不成立。

        限流冷却不归它管：loader 没换，对方站点刚给的回绝还在有效期，换了行集
        也得等完（换了 loader 的走 reset）。"""
        self._halted = False

    def reset(self) -> None:
        """换了 loader（刷新成功 / 阅读屏换目标）：停手标记与限流冷却都不带过来。

        新 loader 的首批是刚刚才拿到的——对方此刻肯给数据，上一篇 / 上一个流的
        回绝没有理由继续挡着；真还限的话，接下来第一批会再报 429，重新冷却。
        在途的一轮不归它管：换 loader 的动线自己取消 worker 组。"""
        self._halted = False
        self._cool_manual = False
        self._cool_until = 0.0
        self._stop_cool_timer()
        # 批间隔也不带过来：新 loader 的首批是刚刚才拿到的，紧跟它的第一批补货不等
        # 上一个 loader 留下的间隔（首屏尽快出来，见 AUTO_BATCH_INTERVAL）
        self._last_batch_at = None

    def rate_limited(self, seconds: float) -> None:
        """一批撞上 429（宿主在 take_batch 里判，时长见 cooldown_for）：自动补货
        冷却 seconds 秒，到点自己续上——用户还停在底部附近的话，不用再按键。"""
        self._cool_until = time.monotonic() + seconds
        self._stop_cool_timer()
        if self._owner is not None:
            token: object = object()
            self._cool_token = token
            self._cool_timer = self._owner.set_timer(seconds, lambda: self._cooled_down(token))

    def _stop_cool_timer(self) -> None:
        if self._cool_timer is not None:
            self._cool_timer.stop()
            self._cool_timer = None
        self._cool_token = None

    async def _cooled_down(self, token: object) -> None:
        """冷却到点（定时器回调；Textual 直接在定时器任务里 await 它）。"""
        if token is not self._cool_token:
            return  # 作废的那次冷却迟到的回调：什么都不做，新定时器在后面
        self._cool_timer, self._cool_token = None, None
        await self._host.cooled_down()
        if self._cool_manual:
            self._cool_manual = False
            # 与 request 同一条规矩：屏被盖住就不取。用户已经开进了阅读屏 / 弹层，
            # 这时往刚被限流的站点发请求、把失败 / 限流提示弹到人家正在读的屏上，
            # 都是在替一个没人在看的列表干活；回前台的 ScreenResume 会再请求
            if self._owner is not None and in_front(self._owner):
                self.manual(prefetch=True)
        else:
            self.request(prefetch=True)

    def _notify_cooling(self, left: float) -> None:
        if self._owner is not None:
            feedback.info(self._owner, t("feedback.rate_limited_wait", n=math.ceil(left)))

    async def wait_idle(self) -> None:
        """等在途的一轮收尾（连排队的手动一批一起）。宿主整屏重排前调：半路拆屏，
        迟到的一批没处挂（尾行已被清掉），或者重排与它各挂一遍同一批。"""
        while self._run is not None:
            await self._idle.wait()

    # ---- 一轮 ----

    async def load(self, *, auto: bool = False, prefetch: bool = False) -> None:
        """一轮：取一批，等它量完再判，还差就接着取。

        auto = 这一轮没人按键；prefetch = 触发它的原因是用户往下走到了预取区。
        两者只影响续拉按哪条判据、拉空时出不出声（出声与否在宿主的 take_batch）。

        在途时按了 Ctrl+N（manual 记的 _queued）：跑完接着取一批，在同一个 worker
        里续——在途标记从头占到尾，等它的 wait_idle 不会在两批之间放人过去。
        那一批没进展（失败 / 拉空）时同样不丢：反馈照给，排队的这一下接着取。"""
        if self._run is not None or not self._host.can_load() or self._host.exhausted():
            return
        run: object = object()
        self._run, self._queued = run, False
        self._idle.clear()
        try:
            while True:
                if not auto:
                    self._halted = False  # 手动重试：重新给自动补货上膛
                if await self._take(auto=auto):
                    await self.settle()
                    await self._keep_going(prefetch=prefetch, run=run)
                else:
                    self._no_progress()
                if not self._queued:
                    return
                self._queued = False
                auto, prefetch = False, False  # 排队的手动一批
                if self._run is not run or not self._host.can_load():
                    return
                if self._host.exhausted():
                    self._host.no_more()
                    return
        finally:
            if self._run is run:
                self._run = None
                self._idle.set()
                self._pending_prefetch = False  # 在途期间记的预取触发只对这一轮有效

    async def _take(self, *, auto: bool) -> bool:
        """取一批。先告诉宿主在途了，再等够最小间隔（见 AUTO_BATCH_INTERVAL）——
        手动 Ctrl+N 与翻页不发请求的 loader 不等。"""
        await self._host.batch_pending(auto=auto)
        if auto and self._host.remote_pages():
            last = self._last_batch_at
            if last is not None:
                wait = last + AUTO_BATCH_INTERVAL - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
        self._last_batch_at = time.monotonic()
        return await self._host.take_batch(auto=auto)

    def _no_progress(self) -> None:
        """一批没进展：自动补货停手。被限流的那批不算——冷却本身就是停手，到点
        宿主调过 rate_limited 之后，这里就还处在冷却中，由它接管；在途时按下的
        Ctrl+N 也不丢：限流排到冷却到点，普通失败 / 拉空则由 load 接着再取一批。"""
        if self.cooling() == 0:
            self._halted = True
        elif self._queued:
            self._queued = False
            self._cool_manual = True

    async def _keep_going(self, *, prefetch: bool, run: object) -> None:
        """续拉循环：还差就再取一批，直到不差 / 到头 / 没进展 / 换了目标 / 到轮数上限。"""
        for _ in range(_MAX_ROUNDS):
            if self._run is not run or not self._host.can_load() or self._host.exhausted():
                return
            # 在途期间到的预取触发（见 request）在这儿兑现：这一轮剩下的判定都按预取量
            prefetch = prefetch or self._pending_prefetch
            self._pending_prefetch = False
            if not self.needs(prefetch):
                return
            if not await self._take(auto=True):
                self._no_progress()
                return
            await self.settle()

    def needs(self, prefetch: bool = False) -> bool:
        """按容器此刻的几何量要不要取（判据见 layout.needs_more）；量不了 = 不取。"""
        content = self._host.content_height()
        if content is None:
            return False
        view = self._host.container()
        return needs_more(
            content_height=content,
            view_height=view.size.height,
            scroll_y=view.scroll_y,
            prefetch=prefetch,
        )

    async def settle(self) -> None:
        """等容器里的内容量完再继续。

        行 / 楼层挂上去后高度要等布局做完才有（首屏那次尤其如此）：紧接着量会把
        没量的当成 0 高，判成「没铺满」而多发请求。做完的判据是两轮量到一样、且
        子部件全都量到了高度——不能只看稳定：Markdown 的内部块是分步异步挂的，
        中间会有一拍看着稳定、其实还有一大半是 0 高（阅读屏上实测偶发）。等过
        _STRICT_ROUNDS 轮还有 0 高的，就当它本来就是 0 高（宿主不该挂这种部件），
        退回只看稳定，免得白等到顶。容器已收尾（排不进去）就直接走。

        自绘的虚拟列表没有可等的：行高是算出来的，行集一换就定稿（它的
        content_height 直接给准数）。"""
        view = self._host.container()
        if isinstance(view, VirtualList) or not view.children:
            return
        before = child_heights(view)
        for round_ in range(_LAYOUT_WAIT_ROUNDS):
            measured = asyncio.Event()
            if not view.call_after_refresh(measured.set):
                return
            await measured.wait()
            after = child_heights(view)
            if after == before and (all(after) or round_ >= _STRICT_ROUNDS):
                return
            before = after

    def _start(self, *, auto: bool, prefetch: bool) -> None:
        if self._owner is None:
            return  # 没有宿主屏：只验判定的单元测试

        async def run() -> None:
            await self.load(auto=auto, prefetch=prefetch)

        # 传协程函数而不是协程对象：worker 若在开跑前被取消（换目标取消整组 /
        # 收尾取消全部），没启动过的协程对象会在 GC 时报 never-awaited
        work: WorkType[None] = run  # 显式定 ResultType：mypy 从嵌套函数推不出来
        self._owner.run_worker(work, name="scroll-load", group=self._group)
