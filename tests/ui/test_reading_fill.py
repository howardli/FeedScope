"""阅读屏家族的滚动加载：详情屏楼层与回答屏评论共用主列表那台引擎（ui/scroll_load）。

夹具是 StubSourceShort：一行正文的短楼层 / 短评论，首批铺不满视口。90×36 的终端
里正文视口 34 行；详情屏固定开销 7 行（标题 5 + 分隔线 + 区块头），每个楼层 5 行
（分隔线 + 头 2 + 正文），尾行 3 行；回答屏固定开销 11 行，评论楼层同为 5 行。

几何判据本身的边界在 test_auto_fill.py（主列表）与 test_scroll_load.py（引擎）；
这里验的是接到阅读屏上的行为：首批铺满、预取区边界、滚到底连拉到头、失败 /
拉空后的停手与 Ctrl+N 重试、重排与在途一批互斥、被盖住时不补货、撞 429 后的
限流冷却（尾行暂停提示、到点自己续上、换篇不带冷却）。
"""

from __future__ import annotations

import asyncio

from textual.containers import VerticalScroll
from textual.widgets import Static

from feedscope.core.errors import SourceError
from feedscope.core.loaders import DetailLoader
from feedscope.core.models import Answer, FeedItem
from feedscope.ui import scroll_load
from feedscope.ui.app import FeedScopeApp
from feedscope.ui.screens.answer import AnswerScreen
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.screens.help import HelpScreen
from tests.support.stubs import PagedCommentsLoader, PagedDetailLoader, StubSourceShort
from tests.support.tui import last_notification, settle

SIZE = (90, 36)
VIEW = 34  # 正文视口高：36 行减 Header / Footer


class GatedDetailLoader(PagedDetailLoader):
    """第一次 load_more 卡在闸上（attempts 记发起次数）：驱动「一批在途」的时序。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.gate = asyncio.Event()
        self.attempts = 0
        self.closed = False

    async def load_more(self) -> list[Answer]:
        self.attempts += 1
        if self.attempts == 1:
            await self.gate.wait()
        return await super().load_more()

    async def close(self) -> None:
        self.closed = True


class FlakyDetailLoader(PagedDetailLoader):
    """第一次 load_more 抛错（非 SourceError：验证出口补「源标签 + 动作」前缀），之后正常。"""

    attempts = 0

    async def load_more(self) -> list[Answer]:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("模拟楼层接口 500")
        return await super().load_more()


class BlipDetailLoader(PagedDetailLoader):
    """第一次 load_more 拉空但没到头（网慢），之后正常。"""

    attempts = 0

    async def load_more(self) -> list[Answer]:
        self.attempts += 1
        if self.attempts == 1:
            return []
        return await super().load_more()


class StubLikeDetailLoader(PagedDetailLoader):
    """要到拉空那一次自己才承认到头的 loader（StubFeedLoader / StubCommentsLoader 的形态）。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._emptied = False

    @property
    def done(self) -> bool:
        return self._emptied

    async def load_more(self) -> list[Answer]:
        new = await super().load_more()
        if not new:
            self._emptied = True
        return new


class Throttle:
    """混进翻页 loader：fail 的时候第一次 load_more 撞 429，之后照常给批——驱动限流
    冷却的动线。"""

    def __init__(self, *args, fail: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.attempts = 0
        self.fail = fail

    async def load_more(self):
        self.attempts += 1
        if self.fail and self.attempts == 1:
            raise SourceError("短桩 请求失败（HTTP 429）", status=429)
        return await super().load_more()


class ThrottledDetailLoader(Throttle, PagedDetailLoader):
    """详情楼层版。"""


class ThrottledCommentsLoader(Throttle, PagedCommentsLoader):
    """评论层版（同一台引擎、同一套尾行）。"""


def _cooling_ends_soon(screen) -> None:
    """把冷却「拨」到只剩 0.1 秒。真冷却动辄几十秒，用例等不起；走的是宿主报 429 的
    同一个入口（再来一次更短的冷却，旧定时器作废），到点仍由定时器自己触发。"""
    screen.fill.rate_limited(0.1)


def _content(body: VerticalScroll) -> int:
    return sum(w.outer_size.height for w in body.children)


def _floors(screen) -> int:
    return len(screen.query(".floor-head"))


def _loaded(screen) -> int:
    loader = screen.loader
    assert loader is not None, "首载还没回来"
    if isinstance(screen, AnswerScreen):
        return len(loader.comments)
    return len(loader.doc.answers)


async def _calm(pilot) -> None:
    """空转几拍：让首布局后的自愈重排（150ms 防抖）之类迟到的消息先落地。"""
    await asyncio.sleep(0.4)
    await pilot.pause()


async def _idle(pilot, screen) -> bool:
    """等补货收尾：没有在途的一轮，且屏上楼层与已加载的条数对得上。"""
    return await settle(pilot, lambda: not screen.fill.busy and _floors(screen) == _loaded(screen))


async def _open_detail(pilot, app: FeedScopeApp) -> DetailScreen:
    assert await settle(pilot, lambda: len(app.main.items) == 3), "列表加载"
    await pilot.press("enter")
    assert await settle(
        pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
    ), "详情渲染"
    screen = app.screen
    assert isinstance(screen, DetailScreen)
    assert await _idle(pilot, screen), "首批上屏收尾"
    await _calm(pilot)
    return screen


async def _open_answer(pilot, app: FeedScopeApp, detail: DetailScreen) -> AnswerScreen:
    await pilot.press("enter")  # 视口在顶部：Enter 落到回答 1
    assert await settle(pilot, lambda: isinstance(app.screen, AnswerScreen)), "进回答屏"
    answer = app.screen
    assert isinstance(answer, AnswerScreen)
    assert await settle(pilot, lambda: answer.loader is not None), "评论按需请求"
    assert await _idle(pilot, answer), "评论首批上屏收尾"
    await _calm(pilot)
    return answer


def _use_loader(monkeypatch, make) -> None:
    """换掉桩源的 open_detail：make(item) 给 loader（记录用例自己做的事）。"""

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        return make(item)

    monkeypatch.setattr(StubSourceShort, "open_detail", open_detail)


# ---- 首屏铺满 / 预取区边界 / 到头 ----


def test_detail_first_screen_is_filled(short_registry) -> None:
    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            body = detail.query_one("#detail-body", VerticalScroll)
            n = len(detail.loader.doc.answers)
            # 首批 3 条（25 行）铺不满 34 行 → 续拉一批到 40 行；再拉就是多发
            assert n >= 6 and _content(body) >= VIEW, "首批没铺满：自动续拉到铺满"
            assert detail.loader.loads == n // 3 - 1, "每批 3 条：取的批数对得上"
            assert len(detail.query(".tail-hint")) == 1 and not detail.query(".tail-eof"), (
                "没到头：尾行是加载预告，不是 EOF"
            )
            assert body.scroll_y == 0, "补货不挪视口"
            loads = detail.loader.loads
            await asyncio.sleep(0.3)
            await pilot.pause()
            assert detail.loader.loads == loads, "铺满之后不多拉"

    asyncio.run(run())


def test_detail_prefetch_boundary(short_registry, monkeypatch) -> None:
    """一批 13 条：首批 75 行，铺满且离底 41 行（超过一屏）——顶部不预取；
    滚到离底 36 行仍不取，33 行才取。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_BATCH", 13)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            body = detail.query_one("#detail-body", VerticalScroll)
            assert len(detail.loader.doc.answers) == 13 and detail.loader.loads == 0, "顶部不在预取区"

            body.scroll_to(y=5, animate=False)
            await _calm(pilot)
            assert detail.loader.loads == 0, "75 - 5 - 34 = 36 行 > 一屏：不取"

            body.scroll_to(y=8, animate=False)
            assert await settle(pilot, lambda: detail.loader.loads == 1), "75 - 8 - 34 = 33 行 ≤ 一屏：取"
            assert await _idle(pilot, detail)
            assert len(detail.loader.doc.answers) == 26, "取一批就出预取区，不再连拉"
            assert body.scroll_y == 8, "视口停在滚动到的位置，不跳"

    asyncio.run(run())


def test_doc_done_from_the_start_never_loads(short_registry, monkeypatch) -> None:
    """本来就只有一批（loader 一上手就到头）：一次都不取，尾行直接是 EOF 标记。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_MORE", 0)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            assert len(detail.loader.doc.answers) == 3 and detail.loader.loads == 0
            assert len(detail.query(".tail-eof")) == 1 and not detail.query(".tail-hint")
            assert not detail.fill.halted, "到头不是停手"

    asyncio.run(run())


def test_empty_batch_at_the_end_shows_eof(short_registry, monkeypatch) -> None:
    """内容铺不满、loader 又要到拉空才承认到头：续拉一次拉空即到头，尾行给 EOF。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_MORE", 0)
    _use_loader(monkeypatch, lambda item: StubLikeDetailLoader(*StubSourceShort.answer_batches()))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            assert await settle(pilot, lambda: detail._exhausted), "拉空即到头"
            assert len(detail.loader.doc.answers) == 3 and detail.loader.loads == 1
            assert len(detail.query(".tail-eof")) == 1 and not detail.query(".tail-hint")
            assert last_notification(app) == "", "自动补货拉空不出声"

    asyncio.run(run())


def test_scrolling_to_the_end_chains_until_done(short_registry) -> None:
    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            body = detail.query_one("#detail-body", VerticalScroll)
            end = body.max_scroll_y  # 首屏 40 行，视口 34：只能滚 6 行
            body.scroll_end(animate=False)
            assert await settle(pilot, lambda: detail._exhausted), "滚到底：一批批接着取到头"
            assert len(detail.loader.doc.answers) == 15 and detail.loader.loads == 4, "首批之外 4 批全取来"
            assert len(detail.query(".tail-eof")) == 1 and not detail.query(".tail-hint"), "尾行换成 EOF"
            assert body.scroll_y == end, "新楼层接在底部，视口停在原阅读断点"

    asyncio.run(run())


def test_taller_terminal_refills(short_registry) -> None:
    """只改高（不重排）：内容比新视口矮了就续拉。"""
    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            before = len(detail.loader.doc.answers)
            await pilot.resize_terminal(90, 60)
            assert await settle(
                pilot, lambda: len(detail.loader.doc.answers) > before
            ), "视口变高：原来的内容不够铺满，接着拉"
            assert await _idle(pilot, detail)
            body = detail.query_one("#detail-body", VerticalScroll)
            assert body.size.height == 58 and _content(body) >= 58
            assert detail._rendered_width == 90, "只改高不重排"

    asyncio.run(run())


# ---- 停手与手动出口 ----


def test_failed_batch_halts_until_ctrl_n(short_registry, monkeypatch) -> None:
    _use_loader(monkeypatch, lambda item: FlakyDetailLoader(*StubSourceShort.answer_batches()))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            assert detail.fill.halted, "失败：自动补货停手"
            assert "短桩 加载更多失败" in last_notification(app), "失败要出声"
            assert "模拟楼层接口 500" in last_notification(app)
            assert len(detail.loader.doc.answers) == 3
            assert len(detail.query(".tail-hint")) == 1, "尾行保留加载预告（手动出口）"
            assert not detail.query(".more-loading"), "加载行摘掉了"

            body = detail.query_one("#detail-body", VerticalScroll)
            body.scroll_end(animate=False)
            await _calm(pilot)
            assert detail.loader.attempts == 1, "停手后滚动不再自动重试"

            await pilot.press("ctrl+n")
            assert await settle(pilot, lambda: len(detail.loader.doc.answers) >= 6), "Ctrl+N 重试成功"
            assert await _idle(pilot, detail)
            assert not detail.fill.halted, "手动重试重新上膛"

    asyncio.run(run())


def test_empty_batch_halts_silently(short_registry, monkeypatch) -> None:
    """拉空但没到头（网慢）：不出声、停手、尾行留着预告；Ctrl+N 再试。"""
    _use_loader(monkeypatch, lambda item: BlipDetailLoader(*StubSourceShort.answer_batches()))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            assert detail.fill.halted and detail.loader.attempts == 1
            assert last_notification(app) == "", "自动补货拉空不出声"
            assert len(detail.loader.doc.answers) == 3
            assert len(detail.query(".tail-hint")) == 1, "尾行保留加载预告"

            await pilot.press("ctrl+n")
            assert await settle(pilot, lambda: len(detail.loader.doc.answers) >= 6), "Ctrl+N 重试取到了"
            assert await _idle(pilot, detail)

    asyncio.run(run())


def test_ctrl_n_during_in_flight_batch_is_coalesced(short_registry, monkeypatch) -> None:
    """一批在途时连按 Ctrl+N：不打断、不重复取，跑完接着补一批（两次按键算一次）。"""
    made: list[GatedDetailLoader] = []

    def make(item: FeedItem) -> GatedDetailLoader:
        made.append(GatedDetailLoader(*StubSourceShort.answer_batches()))
        return made[-1]

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and made and made[0].attempts == 1
            ), "首批铺不满：首屏的续拉在途，卡在闸上"
            loader = made[0]
            await pilot.press("ctrl+n")
            await pilot.press("ctrl+n")
            assert loader.attempts == 1, "在途时不重复起"

            loader.gate.set()
            assert await _idle(pilot, app.screen)
            assert loader.loads == 2, "在途的一批 + 排队的一批"
            assert len(app.screen.loader.doc.answers) == 9

    asyncio.run(run())


# ---- 与重排 / 换目标 / 前台的互斥 ----


def test_rerender_waits_for_in_flight_batch(short_registry, monkeypatch) -> None:
    """改宽的重排撞上一批在途：先等它落地再拆屏——不丢批、不重复挂。"""
    made: list[GatedDetailLoader] = []

    def make(item: FeedItem) -> GatedDetailLoader:
        made.append(GatedDetailLoader(*StubSourceShort.answer_batches()))
        return made[-1]

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and made and made[0].attempts == 1
            ), "首屏的续拉在途"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            await _calm(pilot)  # 先让首布局后的自愈重排（如果有）过去

            await pilot.resize_terminal(110, 36)
            await asyncio.sleep(0.4)  # 重排防抖 150ms 已到点
            await pilot.pause()
            assert detail._settled is False, "重排停在这一步：等在途的一批"
            assert _floors(detail) == 3, "在途的一批落地前不拆屏"

            made[0].gate.set()
            assert await _idle(pilot, detail), "一批落地、重排收尾"
            assert detail._settled is True and detail._rendered_width == 110, "重排完成了"
            n = len(detail.loader.doc.answers)
            assert n >= 6
            heads = sorted(int(w.name) for w in detail.query(".floor-head"))
            assert heads == list(range(n)), f"每个楼层恰好挂一次，实际 {heads}"

    asyncio.run(run())


def test_retarget_cancels_in_flight_batch(short_registry, monkeypatch) -> None:
    """←/→ 换篇：在途的一批连同旧 loader 一起作废，迟到结果不上屏；新篇照常自己铺满。"""
    made: list[DetailLoader] = []

    def make(item: FeedItem) -> DetailLoader:
        cls = GatedDetailLoader if item.id == "i0" else PagedDetailLoader
        made.append(cls(*StubSourceShort.answer_batches()))
        return made[-1]

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and made and made[0].attempts == 1
            ), "第一篇的续拉在途"
            detail = app.screen
            assert isinstance(detail, DetailScreen)

            await pilot.press("right")
            assert await settle(pilot, lambda: detail.item.id == "i2"), "] 换到下一篇可读的"
            assert await _idle(pilot, detail)
            assert detail.loader is made[1], "换出旧 loader"
            assert made[0].closed, "旧 loader 关掉"
            assert len(detail.loader.doc.answers) >= 6 and not detail.fill.halted, "新篇自己铺满"

            made[0].gate.set()  # 被取消的那一批此刻才回来
            await _calm(pilot)
            assert _floors(detail) == len(detail.loader.doc.answers), "迟到结果不上屏、不留加载行"
            assert not detail.query(".more-loading")

    asyncio.run(run())


def test_covered_screen_waits_for_resume(short_registry) -> None:
    """被帮助弹层盖住时不补货（看不见，补了也是打扰）；退场回到前台再按新视口补。"""
    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            before = len(detail.loader.doc.answers)
            await pilot.press("f1")
            assert await settle(pilot, lambda: isinstance(app.screen, HelpScreen)), "F1 帮助"

            await pilot.resize_terminal(90, 60)
            await _calm(pilot)
            assert len(detail.loader.doc.answers) == before, "被盖住：不补"

            await pilot.press("escape")
            assert await settle(
                pilot, lambda: len(detail.loader.doc.answers) > before
            ), "回到前台：按新视口补货"
            assert await _idle(pilot, detail)
            body = detail.query_one("#detail-body", VerticalScroll)
            assert _content(body) >= 58

    asyncio.run(run())


# ---- 回答屏的评论层 ----


def test_comments_prefetch_on_scroll(short_registry, monkeypatch) -> None:
    """评论一批 13 条：首批 79 行；滚到离底 33 行才取下一批。"""
    monkeypatch.setattr(StubSourceShort, "COMMENT_BATCH", 13)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            answer = await _open_answer(pilot, app, detail)
            body = answer.query_one("#answer-body-scroll", VerticalScroll)
            assert len(answer.loader.comments) == 13 and answer.loader.loads == 0, "顶部不在预取区"

            body.scroll_to(y=12, animate=False)
            assert await settle(pilot, lambda: answer.loader.loads == 1), "进了预取区：取一批"
            assert await _idle(pilot, answer)
            assert len(answer.loader.comments) == 26 and body.scroll_y == 12

    asyncio.run(run())


def test_short_comment_thread_loads_to_its_end(short_registry) -> None:
    """评论一共 10 条 64 行（不到两屏）：一滚动就连拉到头，尾行 EOF。"""
    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            answer = await _open_answer(pilot, app, detail)
            body = answer.query_one("#answer-body-scroll", VerticalScroll)
            assert len(answer.loader.comments) >= 4, "首批铺不满：自己续拉"
            # 正好铺满时多取一批（视口滚不动的话，下面这一下滚动是空操作，预取没有触发源）
            assert _content(body) > VIEW or answer._exhausted, "内容溢出视口：滚得动"

            body.scroll_to(y=1, animate=False)
            assert await settle(pilot, lambda: answer._exhausted), "滚一下：接着取到头"
            assert await _idle(pilot, answer)
            assert len(answer.loader.comments) == 10 and answer.loader.loads == 4, "首批之外 4 批全取来"
            assert len(answer.query(".tail-eof")) == 1 and not answer.query(".tail-hint")

    asyncio.run(run())


def test_empty_body_floor_is_not_mounted(short_registry, monkeypatch) -> None:
    """空正文的楼层不挂 Markdown：空 Markdown 上屏是 0 高，会让「等布局」白等
    （ScrollLoad.settle）。楼层头照常，补货照常。"""

    def make(item: FeedItem) -> PagedDetailLoader:
        batches = StubSourceShort.answer_batches()
        batches[0][1] = Answer("空答", "", "")
        return PagedDetailLoader(*batches)

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            n = len(detail.loader.doc.answers)
            assert n >= 6 and len(detail.query(".floor-head")) == n, "每个楼层都有头"
            assert len(detail.query(".floor-body")) == n - 1, "空正文的那一层没有正文部件"
            assert any("空答" in str(w.content) for w in detail.query(".floor-head"))

    asyncio.run(run())


def test_rounds_are_capped_on_screen_too(short_registry, monkeypatch) -> None:
    """一批只来一条、终端又拉得很高（120 行）：一轮到轮数上限就停，不自己续拉；
    用户再按 Ctrl+N 才续下一轮。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_BATCH", 1)
    monkeypatch.setattr(StubSourceShort, "ANSWER_MORE", 60)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 120)) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
            ), "详情渲染"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            assert await _idle(pilot, detail)
            await _calm(pilot)
            body = detail.query_one("#detail-body", VerticalScroll)
            assert _content(body) < body.size.height, "还是没铺满：是被上限叫停的"
            assert detail.loader.loads == 11, "首批 + 连拉 10 批"
            assert not detail.fill.halted and not detail.fill.busy
            await asyncio.sleep(0.6)
            await pilot.pause()
            assert detail.loader.loads == 11, "到顶之后不再自己续拉"

            await pilot.press("ctrl+n")
            assert await _idle(pilot, detail), "手动再续一轮"
            assert detail.loader.loads == 21, "这一轮里铺满了：7 + 5×22 + 3 ≥ 118"
            assert _content(body) >= body.size.height

    asyncio.run(run())


def test_content_growing_is_not_a_resize(short_registry, monkeypatch) -> None:
    """正文容器只把「视口的宽高真变了」报给屏：一轮之后内容才变长（迟到的正文块）
    不重新触发一轮，轮数上限不靠时序成立；视口真的变了才接着补。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_BATCH", 1)
    monkeypatch.setattr(StubSourceShort, "ANSWER_MORE", 60)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 120)) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
            ), "详情渲染"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            assert await _idle(pilot, detail)
            await _calm(pilot)
            assert detail.loader.loads == 11, "到轮数上限停手（视口还是没铺满）"

            body = detail.query_one("#detail-body", VerticalScroll)
            await body.mount(Static("迟到的内容", classes="floor-body"))  # 一轮之后内容才变长
            await _calm(pilot)
            assert detail.loader.loads == 11, "内容变长不算改尺寸：不重新触发一轮"

            await pilot.resize_terminal(90, 100)  # 只改高：视口 118 → 98 行
            assert await settle(pilot, lambda: detail.loader.loads > 11), "视口变了才接着补"
            assert await _idle(pilot, detail)
            assert detail.loader.loads == 17, "71 行补到够 98 行：6 批"
            assert _content(body) >= 98

    asyncio.run(run())


# ---- 在途提示：不等批间隔 ----


def test_loading_tail_lights_up_while_the_batch_waits_for_its_interval(
    short_registry, monkeypatch
) -> None:
    """滚到底触发的自动批可能要等批间隔才发得出去：尾行的加载提示不等间隔，触发
    就换上——修复前它跟在间隔后面，滚到底先愣一秒多。"""
    monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 60.0)  # 首批之后每批等一分钟

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
            ), "详情渲染"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            assert await _idle(pilot, detail), "首屏铺满（紧跟首载的第一批不等间隔）"
            body = detail.query_one("#detail-body", VerticalScroll)

            body.scroll_to(y=10**6, animate=False)  # 到底：触发预取
            assert await settle(pilot, lambda: detail.fill.busy), "一轮在途"
            assert len(detail.query(".more-loading")) == 1 and not detail.query(".tail-hint"), (
                "加载行已经亮了"
            )
            assert detail.loader.loads == 1, "请求其实还没发出去（在等间隔）"

    asyncio.run(run())


# ---- 限流：429 不是加载失败，冷却到点自己续上 ----


def test_prefetch_rate_limited_cools_down_then_resumes(short_registry, monkeypatch) -> None:
    """滚动预取撞 429：不报「加载失败」，尾行换成常驻的暂停提示；冷却中滚动不发请求、
    Ctrl+N 只说还要等多久；到点补上排队的那下按键，尾行换回加载预告。"""
    monkeypatch.setattr(StubSourceShort, "ANSWER_BATCH", 8)  # 首屏 47 行铺满，滚一下才预取
    _use_loader(monkeypatch, lambda item: ThrottledDetailLoader(*StubSourceShort.answer_batches()))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            loader = detail.loader
            assert isinstance(loader, ThrottledDetailLoader) and loader.attempts == 0
            body = detail.query_one("#detail-body", VerticalScroll)

            body.scroll_to(y=8, animate=False)
            assert await settle(pilot, lambda: loader.attempts == 1 and detail.fill.cooling() > 0), (
                "滚进预取区取下一批：撞 429 进冷却"
            )
            assert await _idle(pilot, detail)
            assert not detail.fill.halted, "限流不是加载失败：不停手"
            assert len(detail.query(".tail-cooldown")) == 1 and not detail.query(".tail-hint")
            assert "请求太频繁" in str(detail.query_one(".tail-cooldown").content), "常驻提示说清为什么停了"
            assert last_notification(app) == "短桩 请求太频繁，30 秒后自动重试"
            assert not detail.query(".more-loading"), "加载行摘掉了"

            body.scroll_to(y=3, animate=False)  # 冷却中来回滚：都不发请求
            body.scroll_to(y=14, animate=False)
            await _calm(pilot)
            await pilot.press("ctrl+n")  # 冷却中按键：不立刻重试，只说还要等多久
            assert loader.attempts == 1
            assert last_notification(app).startswith("请求太频繁，约 ")

            _cooling_ends_soon(detail)
            assert await settle(pilot, lambda: loader.attempts == 2), "到点补上排队的那下按键"
            assert await _idle(pilot, detail)
            assert len(detail.loader.doc.answers) == 16, "90 - 14 - 34 = 42 行 > 一屏：一批就出预取区"
            assert not detail.query(".tail-cooldown") and len(detail.query(".tail-hint")) == 1, (
                "尾行换回加载预告"
            )
            assert detail.fill.cooling() == 0

    asyncio.run(run())


def test_fill_rate_limited_resumes_without_a_keypress(short_registry, monkeypatch) -> None:
    """首屏铺不满、续拉撞 429：没人按键，到点也按几何自己续上。"""
    _use_loader(monkeypatch, lambda item: ThrottledDetailLoader(*StubSourceShort.answer_batches()))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.fill.cooling() > 0
            ), "首屏续拉撞 429：进冷却"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            assert await _idle(pilot, detail)
            assert len(detail.loader.doc.answers) == 3, "被拒的那一批没上屏"

            _cooling_ends_soon(detail)
            assert await settle(pilot, lambda: len(detail.loader.doc.answers) > 3), "到点自己续上"
            assert await _idle(pilot, detail)
            assert _content(detail.query_one("#detail-body", VerticalScroll)) >= VIEW, "续拉到铺满"
            assert not detail.query(".tail-cooldown") and detail.fill.cooling() == 0

    asyncio.run(run())


def test_comments_rate_limited_cools_down_too(short_registry, monkeypatch) -> None:
    """回答屏的评论层同一套：429 → 尾行暂停提示 + toast，到点自己续上。"""

    async def open_comments(self, index: int) -> ThrottledCommentsLoader:
        return ThrottledCommentsLoader(*StubSourceShort.comment_batches())

    monkeypatch.setattr(PagedDetailLoader, "open_comments", open_comments)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app)
            answer = await _open_answer(pilot, app, detail)
            loader = answer.loader
            assert isinstance(loader, ThrottledCommentsLoader)
            assert loader.attempts == 1 and answer.fill.cooling() > 0, "评论续拉撞 429：进冷却"
            assert last_notification(app) == "短桩 请求太频繁，30 秒后自动重试"
            assert len(answer.query(".tail-cooldown")) == 1 and not answer.query(".tail-hint")

            _cooling_ends_soon(answer)
            assert await settle(pilot, lambda: loader.attempts > 1), "到点自己续上"
            assert await _idle(pilot, answer)
            assert not answer.query(".tail-cooldown") and answer.fill.cooling() == 0

    asyncio.run(run())


def test_comments_first_load_rate_limited_waits_out_the_cooldown(
    short_registry, monkeypatch
) -> None:
    """评论首载（进回答屏那一下）撞 429：也进冷却——不报「加载失败」的错误 toast；
    Ctrl+N 不立刻重发（只说还要等多久）；到点屏在前台就自己重走首载。"""
    calls = {"n": 0}

    async def open_comments(self, index: int) -> PagedCommentsLoader:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SourceError("短桩 评论接口限流（HTTP 429）", status=429)
        return PagedCommentsLoader(*StubSourceShort.comment_batches())

    monkeypatch.setattr(PagedDetailLoader, "open_comments", open_comments)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            await _open_detail(pilot, app)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, AnswerScreen) and app.screen._comments_error
            ), "评论首载失败上屏"
            answer = app.screen
            assert isinstance(answer, AnswerScreen)
            assert answer.loader is None and answer.fill.cooling() > 0, "首载撞 429：进冷却"
            assert last_notification(app) == "短桩 请求太频繁，30 秒后自动重试", "提示是限流，不是失败"
            failed = str(answer.query_one(".cm-status", Static).content)
            assert "评论加载失败" in failed, "屏上留着常驻的失败态"

            await pilot.press("ctrl+n")  # 冷却中按键：不立刻重发
            await _calm(pilot)
            assert calls["n"] == 1 and answer.fill.cooling() > 0
            assert last_notification(app).startswith("请求太频繁，约 ")

            _cooling_ends_soon(answer)
            assert await settle(pilot, lambda: answer.loader is not None), "到点自己重走首载"
            assert await _idle(pilot, answer)
            assert calls["n"] == 2 and answer.fill.cooling() == 0
            assert not answer.query(".cm-status"), "评论上屏后失败行摘掉"

    asyncio.run(run())


def test_detail_first_load_rate_limited_waits_out_the_cooldown(
    short_registry, monkeypatch
) -> None:
    """问题详情首载撞 429：同一套协议。冷却中被别的屏盖住的话，到点不重试（没人看着）；
    回前台后 Ctrl+N 照常重试。"""
    calls = {"n": 0}
    batches = StubSourceShort.answer_batches()

    def make(item: FeedItem) -> DetailLoader:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SourceError("短桩 详情接口限流（HTTP 429）", status=429)
        return PagedDetailLoader(*batches)

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.fill.cooling() > 0
            ), "首载撞 429：进冷却"
            detail = app.screen
            assert isinstance(detail, DetailScreen)
            assert detail.loader is None and not detail._rendered
            assert "加载失败" in str(detail.query_one(".read-status", Static).content)
            assert last_notification(app) == "短桩 请求太频繁，30 秒后自动重试"

            await pilot.press("ctrl+n")  # 冷却中按键：不立刻重发
            await _calm(pilot)
            assert calls["n"] == 1
            assert last_notification(app).startswith("请求太频繁，约 ")

            await pilot.press("f1")
            assert await settle(pilot, lambda: isinstance(app.screen, HelpScreen)), "被帮助盖住"
            _cooling_ends_soon(detail)
            await _calm(pilot)
            assert calls["n"] == 1 and detail.fill.cooling() == 0, "被盖住：到点不重试"

            await pilot.press("escape")
            assert await settle(pilot, lambda: app.screen is detail)
            await pilot.press("ctrl+n")  # 回到前台：冷却已过，按键照常重试
            assert await settle(pilot, lambda: detail._rendered), "重走首载上屏"
            assert await _idle(pilot, detail)
            assert calls["n"] == 2

    asyncio.run(run())


def test_detail_first_load_rate_limited_retries_by_itself(short_registry, monkeypatch) -> None:
    """问题详情首载撞 429、屏一直在前台：没人按键，到点也自己重走首载（回答屏那一条
    已经验过，这里验的是详情屏的收尾：重试先挂一行「加载中…」，再经 _replace_body
    一次换上正文）。"""
    calls = {"n": 0}
    batches = StubSourceShort.answer_batches()

    def make(item: FeedItem) -> DetailLoader:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SourceError("短桩 详情接口限流（HTTP 429）", status=429)
        return PagedDetailLoader(*batches)

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.fill.cooling() > 0
            ), "首载撞 429：进冷却"
            detail = app.screen
            assert isinstance(detail, DetailScreen)

            _cooling_ends_soon(detail)
            assert await settle(pilot, lambda: detail._rendered), "到点自己重走首载"
            assert await _idle(pilot, detail)
            assert calls["n"] == 2 and detail.fill.cooling() == 0
            assert not detail.query(".read-status") and not detail.query("#detail-loading")

    asyncio.run(run())


def test_retarget_lifts_the_cooldown(short_registry, monkeypatch) -> None:
    """冷却中按 → 换篇：新篇的首载已经到手，上一篇的限流不该挡着它自己铺满。"""

    def make(item: FeedItem) -> ThrottledDetailLoader:
        batches = StubSourceShort.answer_batches()
        return ThrottledDetailLoader(*batches, fail=item.id == "i0")  # 只有第一篇被限

    _use_loader(monkeypatch, make)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            await pilot.press("enter")
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.fill.cooling() > 0
            ), "第一篇被限：进冷却"
            detail = app.screen
            assert isinstance(detail, DetailScreen)

            await pilot.press("right")
            assert await settle(pilot, lambda: detail.item.id == "i2")
            assert await _idle(pilot, detail)
            assert detail.fill.cooling() == 0, "换篇：上一篇的冷却不带过来"
            assert len(detail.loader.doc.answers) >= 6 and not detail.query(".tail-cooldown")

    asyncio.run(run())
