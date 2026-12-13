"""主列表的自动补货（stub 源全离线）：首屏攒批（铺不满先静默攒够再一次上屏）、
滚近底部预取、停手与手动重试、撞 429 后的限流冷却。

36 行终端下列表视口 33 行，stub 行高 2 行。补货用桩 FillSource 的形状由三个类属性
决定（用例用 monkeypatch 改，用完自动还原）：首批 FIRST 条，之后按 SIZES 逐批给，
loader 是 LOADER（默认 PagedFeedLoader，loads 记请求次数）。首批 40 条 = 80 行高，
比视口多 47 行（超过一屏的预取距离）——不滚动就不会预取，适合测「滚到哪才取」。
"""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from textual.widgets import Label

from feedscope.core import feed_cache
from feedscope.core.errors import SourceError
from feedscope.core.loaders import FeedLoader
from feedscope.core.models import FeedItem
from feedscope.core.registry import _REGISTRY
from feedscope.ui import scroll_load
from feedscope.ui.app import FeedScopeApp
from feedscope.ui.layout import needs_more
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.screens.main import MainScreen
from feedscope.ui.screens.main_feed import FeedFlow
from feedscope.ui.screens.source_setup import ManageSourcesScreen
from feedscope.ui.widgets import FeedListView
from tests.support.stubs import (
    PagedFeedLoader,
    StubSource,
    StubSourceTwo,
    stub_first_batch,
    stub_item,
)
from tests.support.tui import filter_by, last_notification, main_list, settle


class FillSource(StubSource):
    """补货用桩：首批 FIRST 条（开头是基础桩那三条），之后每次加载更多给一批，
    批的大小与批数写在 SIZES 里，给完到头。"""

    FIRST: ClassVar[int] = 3
    SIZES: ClassVar[tuple[int, ...]] = (5,) * 10
    LOADER: ClassVar[type[PagedFeedLoader]] = PagedFeedLoader

    @classmethod
    def _rows(cls, start: int, n: int) -> list[FeedItem]:
        return [stub_item(start + i, "topic", f"{start + i}回复") for i in range(n)]

    async def open_feed(self, name: str) -> FeedLoader:
        batches, start = [], self.FIRST
        for size in self.SIZES:
            batches.append(self._rows(start, size))
            start += size
        return self.LOADER(stub_first_batch() + self._rows(3, self.FIRST - 3), *batches)


class BlipLoader(PagedFeedLoader):
    """第一次翻页拉空但没到头（X 时间线的形态：拉空只是抖动），之后照常给批。"""

    async def load_more(self) -> list[FeedItem]:
        if self.loads == 0:
            self.loads = 1
            return []
        return await super().load_more()


class FlakyLoader(PagedFeedLoader):
    """第一次翻页失败（网络抖动），之后照常给批。"""

    async def load_more(self) -> list[FeedItem]:
        if self.loads == 0:
            self.loads = 1
            raise RuntimeError("模拟补货网络中断")
        return await super().load_more()


class GatedLoader(PagedFeedLoader):
    """翻页卡在闸门上，测试放行才给批：确定性地制造「在途加载」的窗口。"""

    def __init__(self, first: list[FeedItem], *batches: list[FeedItem]) -> None:
        super().__init__(first, *batches)
        self.gate = asyncio.Event()

    async def load_more(self) -> list[FeedItem]:
        await self.gate.wait()
        return await super().load_more()


class ThrottledLoader(PagedFeedLoader):
    """第一次翻页撞 429（之后照常给批）：驱动限流冷却的动线。"""

    async def load_more(self) -> list[FeedItem]:
        if self.loads == 0:
            self.loads = 1
            raise SourceError("存根 请求失败（HTTP 429）", status=429)
        return await super().load_more()


def _swap(*classes) -> None:
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    for cls in classes:
        _REGISTRY[cls.source_id] = cls
    yield
    _REGISTRY.clear()
    _REGISTRY.update(saved)


@pytest.fixture()
def fill_registry():
    """只留补货桩。"""
    yield from _swap(FillSource)


@pytest.fixture()
def fill_two_registry():
    """补货桩 + 一条的对照源：驱动 F2 改启用集。"""
    yield from _swap(FillSource, StubSourceTwo)


class MixedSource(FillSource):
    """长短标题混排（1 行 / 2 行）、元信息宽窄不一：验「不挂载算行高」与实测一致。"""

    FIRST: ClassVar[int] = 14
    SIZES: ClassVar[tuple[int, ...]] = ()

    @classmethod
    def _rows(cls, start: int, n: int) -> list[FeedItem]:
        return [
            FeedItem(
                source="stub",
                id=f"i{start + i}",
                url=f"https://example.com/{start + i}",
                title=f"短标题{start + i}" if i % 2 else "很长很长的标题，用来折成两行的中文文本" * 2,
                kind="topic",
                meta=("1 赞", "12345 赞", "1234567 赞")[i % 3],
            )
            for i in range(n)
        ]


@pytest.fixture()
def mixed_registry():
    """只留长短混排的桩。"""
    yield from _swap(MixedSource)


def _spy_paints(monkeypatch) -> list[int]:
    """记下每次 paint 上屏的条数（首屏攒批验「只上屏一次」）。"""
    paints: list[int] = []
    inner = FeedFlow.paint

    def paint(self, items, source, sub=None, *, settle=False):
        paints.append(len(items))
        return inner(self, items, source, sub, settle=settle)

    monkeypatch.setattr(FeedFlow, "paint", paint)
    return paints


def _loads(app: FeedScopeApp) -> int:
    loader = app.main.flow.loader
    assert isinstance(loader, PagedFeedLoader)
    return loader.loads


def _busy(app: FeedScopeApp) -> bool:
    """有在途（已开跑或已排队）的加载更多 worker。"""
    return app.main.flow.fill.busy or any(w.group == "more" for w in app.main.workers)


async def _settle_fill(pilot, app: FeedScopeApp, *, items: int) -> None:
    """等条数到 items 且补货收尾，再空转几拍确认不再变（没多拉一批）。"""
    assert await settle(pilot, lambda: len(app.main.items) == items and not _busy(app)), (
        f"等 {items} 条并收尾超时，实际 {len(app.main.items)} 条"
    )
    for _ in range(3):
        await asyncio.sleep(0.05)
        await pilot.pause()
    assert len(app.main.items) == items and not _busy(app), "收尾后条数不该再变"


async def _scroll(pilot, view: FeedListView, y: float) -> None:
    view.scroll_to(y=y, animate=False)  # 与滚轮 / 翻页键同一条路：改 scroll_y，列表上报
    for _ in range(3):
        await asyncio.sleep(0.05)
        await pilot.pause()


def _paged(monkeypatch, *, first: int, sizes: tuple[int, ...], loader=None) -> None:
    monkeypatch.setattr(FillSource, "FIRST", first)
    monkeypatch.setattr(FillSource, "SIZES", sizes)
    if loader is not None:
        monkeypatch.setattr(FillSource, "LOADER", loader)


# ---- 判据本体（纯函数）----


def test_needs_more_geometry() -> None:
    """没铺满恒要补；预取只在 prefetch 时看「离底不足一屏」。"""
    # 没铺满：不看滚动位置、不看 prefetch
    assert needs_more(content_height=6, view_height=33, scroll_y=0, prefetch=False)
    # 铺满了：不 prefetch 就不补，哪怕已经滚在最底下
    assert not needs_more(content_height=80, view_height=33, scroll_y=47, prefetch=False)
    # prefetch：视口底边以下不足一屏才补，刚好一屏不补
    assert not needs_more(content_height=80, view_height=33, scroll_y=13, prefetch=True)
    assert needs_more(content_height=80, view_height=33, scroll_y=14, prefetch=True)


# ---- 首批铺满视口 ----


def test_first_screen_fills_viewport(fill_registry) -> None:
    """首批只有 6 行、视口 33 行：启动后自动续拉，刚够铺满就停（不多拉一批）。"""
    asyncio.run(_fill_flow())


async def _fill_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        # 3 + 5 + 5 + 5 = 18 行 × 2 = 36 行高 ≥ 33；再一批就越过「铺满」
        await _settle_fill(pilot, app, items=18)
        view = main_list(app)
        assert view.content_height >= view.size.height, "视口铺满"
        assert _loads(app) == 3
        assert app.sub_title == "18 条 · 18 新", "补进来的批照常计入状态行"
        assert view.scroll_y == 0, "补货不动视口"


def test_exact_fit_first_page_is_topped_up_so_the_list_can_scroll(paged_registry) -> None:
    """首批正好铺满视口（内容高 == 视口高）：列表滚不动，End / ↓ 走到末行也不会有滚动
    事件，滚动预取没有触发源——修复前只剩 Ctrl+N。正好铺满按没铺满算：首屏多取一批，
    内容溢出视口，之后的滚动 / 光标移动照常触发预取。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 83)) as pilot:  # 83 行终端 → 列表视口 80 行 = 首批 40 行 × 2
            assert await settle(pilot, lambda: len(app.main.items) == 42), "正好铺满：多取一批"
            view = main_list(app)
            assert _loads(app) == 1, "溢出视口之后就停，不多拉"
            assert view.content_height > view.size.height and view.max_scroll_y > 0, "滚得动了"
            assert view.scroll_y == 0, "补货不动视口"

    asyncio.run(run())


def test_short_feed_is_not_fetched_again(fill_registry, monkeypatch) -> None:
    """本来就铺不满的流：不为铺满视口多发请求。"""
    _paged(monkeypatch, first=3, sizes=())
    asyncio.run(_short_flow())


async def _short_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=3)
        assert _loads(app) == 0
        assert app.sub_title == "3 条 · 3 新", "状态行是计数，不是「加载更多…」"


# ---- 首屏攒批：铺不满先静默攒够，再一次上屏 ----


def test_first_screen_is_painted_in_one_go(fill_registry, monkeypatch) -> None:
    """首批只有 6 行、视口 33 行：三批都是静默取的，攒够 36 行一次上屏——不一批批
    往上加，状态行也不在「加载更多…」和计数之间翻。"""
    _paged(monkeypatch, first=3, sizes=(5,) * 10)
    paints = _spy_paints(monkeypatch)
    appends: list[int] = []
    inner = FeedFlow._append

    def append(self, new):
        appends.append(len(self.screen.items))
        return inner(self, new)

    monkeypatch.setattr(FeedFlow, "_append", append)
    asyncio.run(_one_go_flow())

    assert paints == [18], "新内容只上屏一次，而且是攒够之后的整屏"
    assert appends == [], "首屏不是一批批追加出来的"


async def _one_go_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=18)
        view = main_list(app)
        assert view.content_height >= view.size.height, "视口铺满"
        assert _loads(app) == 3 and app.sub_title == "18 条 · 18 新"


def test_staging_holds_the_screen_on_loading(fill_registry, monkeypatch) -> None:
    """攒批在途：屏上是空的（没有缓存），状态行停在「加载中…」，不闪中间态。"""
    _paged(monkeypatch, first=3, sizes=(5,) * 10, loader=GatedLoader)
    asyncio.run(_staging_flow())


async def _staging_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: app.main.flow.fill.busy), "攒批在途（卡在闸上）"
        assert await settle(pilot, lambda: app.main.flow.loader is not None)
        for _ in range(4):  # 让攒批走到闸上
            await asyncio.sleep(0.05)
            await pilot.pause()
        assert len(app.main.items) == 0 and not main_list(app).rows, "攒批期间不上屏"
        assert _loads(app) == 0 and app.sub_title == "加载中…", "状态行不翻「加载更多…」"
        hint = app.main.query_one("#empty-hint", Label)
        assert hint.display and "加载中" in str(hint.content), "列表区亮「加载中…」，不是一块空白"

        app.main.flow.loader.gate.set()
        await _settle_fill(pilot, app, items=18)
        assert app.sub_title == "18 条 · 18 新" and not hint.display


def test_cached_list_stays_until_the_fresh_one_fills_the_screen(
    fill_registry, monkeypatch
) -> None:
    """带着缓存切流（知乎推荐一次 10 条的形态）：缓存先画着，新内容攒够一屏才一次
    换上——修复前是「缓存满屏 → 首批到达缩成小半屏 → 再一截截长回来」。"""
    _paged(monkeypatch, first=10, sizes=(10,) * 5, loader=GatedLoader)
    feed_cache.save("stub", "one", FillSource._rows(0, 40))  # 上次留下的 40 条
    paints = _spy_paints(monkeypatch)
    asyncio.run(_cached_swap_flow())

    assert paints == [40, 20], "缓存一次、新内容一次（10 + 10 条才够 33 行）"


async def _cached_swap_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 40 and app.main.flow.fill.busy)
        assert await settle(pilot, lambda: app.main.flow.loader is not None)
        for _ in range(4):
            await asyncio.sleep(0.05)
            await pilot.pause()
        view = main_list(app)
        assert len(view.rows) == 40, "攒批期间屏上还是缓存那一份"
        assert app.sub_title == "缓存 40 条 · 刷新中…"
        assert _loads(app) == 0, "第一批新内容卡在闸上（还没返回）"

        app.main.flow.loader.gate.set()
        await _settle_fill(pilot, app, items=20)
        assert len(view.rows) == 20 and view.content_height >= view.size.height, (
            "换上来的新内容一上手就是满屏"
        )
        assert app.sub_title.startswith("20 条") and "刷新中" not in app.sub_title


def test_staged_height_matches_laid_out_rows(mixed_registry) -> None:
    """攒批判「够不够一屏」靠的是「还没上屏先折一遍」的行高：长短标题混排下与上屏后
    逐行同高（偏小会多取一批，偏大会让首屏铺不满）。两边是同一次折行算术
    （list_render.layout_row），不是两份估算。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 36)) as pilot:
            await _settle_fill(pilot, app, items=14)
            view = main_list(app)
            heights = [row.height for row in view.rows]
            assert sorted(set(heights)) == [1, 2], "夹具确实是 1 行 / 2 行混排"
            assert app.main.flow._staged_height(app.main.items) == view.content_height == sum(
                heights
            ), "估的高 = 上屏后的高"

    asyncio.run(run())


def test_rate_limited_first_screen_pauses_and_resumes(fill_registry, monkeypatch) -> None:
    """首屏攒批撞 429：已经到手的一批先上屏，状态行挂暂停提示（不被计数盖掉），
    冷却到点自己续上。"""
    _paged(monkeypatch, first=10, sizes=(10,) * 5, loader=ThrottledLoader)
    asyncio.run(_throttled_first_screen_flow())


async def _throttled_first_screen_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 10 and not _busy(app))
        assert last_notification(app) == "存根 请求太频繁，30 秒后自动重试"
        assert app.sub_title == "10 条 · 请求太频繁，自动加载暂停", "上屏写的是暂停提示，不是计数"
        assert app.main.flow.fill.cooling() > 0 and not app.main.flow.fill.halted

        _cooling_ends_soon(app)
        # 到点按预取语义续上：补到铺满（20 条）之后，视口底边离内容底部不足一屏，
        # 接着连拉到超过一屏（40 条）为止——与滚一下触发的预取同一个判据
        await _settle_fill(pilot, app, items=40)
        assert _loads(app) == 4 and app.sub_title == "40 条 · 40 新"


# ---- 滚动预取 ----


def test_scroll_into_prefetch_zone_loads_next_batch(fill_registry, monkeypatch) -> None:
    """滚轮 / 翻页键滚动：视口底边离已加载内容的底部不足一屏才取下一批。"""
    _paged(monkeypatch, first=40, sizes=(2,))
    asyncio.run(_scroll_prefetch_flow())


async def _scroll_prefetch_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)  # 80 行高：首批就铺满，离底 47 行
        view = main_list(app)
        assert view.max_scroll_y == 47
        await _scroll(pilot, view, 10)
        assert _loads(app) == 0, "离底部还有 37 行（超过一屏）：不预取"
        await _scroll(pilot, view, 20)
        assert await settle(pilot, lambda: len(app.main.items) == 42), "滚进预取区自动取下一批"
        await _settle_fill(pilot, app, items=42)
        assert _loads(app) == 1 and view.scroll_y == 20, "补货不动视口"


def test_prefetch_status_only_shows_when_you_reach_the_end(fill_registry, monkeypatch) -> None:
    """自动预取：刚进预取区、下面还有一屏可读时状态行不动；真贴到底在等才写
    「加载更多…」——否则往下滚一路都是「加载更多…」和计数来回翻。"""
    _paged(monkeypatch, first=40, sizes=(2,) * 6, loader=GatedLoader)
    asyncio.run(_quiet_status_flow())


async def _quiet_status_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        loader = app.main.flow.loader
        assert isinstance(loader, GatedLoader)
        view = main_list(app)

        await _scroll(pilot, view, 14)  # 进预取区（80 - 14 - 33 = 33 行），离底还有 33 行
        assert await settle(pilot, lambda: _busy(app)), "预取在途"
        for _ in range(4):  # 让这一批走到闸上（取数已开始，进行中状态早该写了）
            await asyncio.sleep(0.05)
            await pilot.pause()
        assert _loads(app) == 0 and app.sub_title == "40 条 · 40 新", "下面还有一屏可读：不写进行中"

        loader.gate.set()
        await _settle_fill(pilot, app, items=42)
        assert _loads(app) == 1 and app.sub_title == "42 条 · 42 新"

        loader.gate = asyncio.Event()  # 下一批重新上闸
        await _scroll(pilot, view, view.max_scroll_y)  # 贴到底
        assert await settle(pilot, lambda: _busy(app) and _loads(app) == 1), "预取在途"
        assert app.sub_title == "42 条 · 加载更多…", "真在等下一批：状态行说正在加载"

        loader.gate.set()
        await _settle_fill(pilot, app, items=52)  # 贴着底：一批批连拉到离开预取区（这里拉到头）
        assert _loads(app) == 6 and app.sub_title == "52 条 · 52 新"  # 6 批 × 2 条全取来


def test_loading_status_lights_up_while_the_batch_waits_for_its_interval(
    fill_registry, monkeypatch
) -> None:
    """滚到底触发的自动批可能要等批间隔才发得出去：进行中提示不等间隔，触发就亮——
    修复前提示跟在间隔后面，滚到底先愣一秒多才有动静。"""
    _paged(monkeypatch, first=40, sizes=(2,) * 5)
    asyncio.run(_pending_status_flow(monkeypatch))


async def _pending_status_flow(monkeypatch) -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.press("ctrl+n")  # 先发一批：把「上一批发出的时刻」压到刚刚
        await _settle_fill(pilot, app, items=42)
        monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 60.0)  # 下一批得等一分钟

        await _scroll(pilot, main_list(app), 10**6)  # 贴到底：触发预取
        assert await settle(pilot, lambda: app.main.flow.fill.busy), "一轮在途"
        assert app.sub_title == "42 条 · 加载更多…", "提示已经亮了"
        assert _loads(app) == 1, "请求其实还没发出去（在等间隔）"


def test_loading_status_catches_up_if_you_reach_the_end_while_the_batch_is_queued(
    fill_registry, monkeypatch
) -> None:
    """排队时下面还有一屏可读（不写进行中），等间隔的这会儿滚到了底：真发出去的
    那一刻补上——人已经在底上等着了。"""
    _paged(monkeypatch, first=40, sizes=(2,) * 5, loader=GatedLoader)
    asyncio.run(_late_arrival_flow(monkeypatch))


async def _late_arrival_flow(monkeypatch) -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        loader = app.main.flow.loader
        assert isinstance(loader, GatedLoader)
        loader.gate.set()
        await pilot.press("ctrl+n")  # 先发一批：把「上一批发出的时刻」压到刚刚
        await _settle_fill(pilot, app, items=42)
        monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 2.0)  # 下一批排队两秒
        loader.gate = asyncio.Event()  # 下一批重新上闸：发出去之后卡在取数上
        view = main_list(app)

        view.scroll_to(y=20, animate=False)  # 进预取区（84 - 20 - 33 = 31 行），离底还有 31 行
        await pilot.pause()
        assert await settle(pilot, lambda: app.main.flow.fill.busy), "一批在途（排队等间隔）"
        assert "加载更多" not in app.sub_title, "下面还有可读的：不写进行中"

        view.scroll_to(y=10**6, animate=False)  # 等间隔的这会儿滚到了底
        assert await settle(pilot, lambda: "加载更多" in app.sub_title), "发出去时补上进行中"
        assert _loads(app) == 1, "这一批才刚发出去"

        loader.gate.set()
        await _settle_fill(pilot, app, items=50)  # 贴着底：连拉到离开预取区（这里拉到头）
        assert _loads(app) == 5 and app.sub_title == "50 条 · 50 新"  # 手动 1 批 + 自动 4 批


def test_end_key_chains_until_out_of_zone(fill_registry, monkeypatch) -> None:
    """翻到底：一批不够离开预取区就接着拉，够了就停。"""
    _paged(monkeypatch, first=40, sizes=(6, 6, 6))
    asyncio.run(_end_chain_flow())


async def _end_chain_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.press("end")
        assert await settle(pilot, lambda: len(app.main.items) == 58), "到底后连拉到离开预取区"
        await _settle_fill(pilot, app, items=58)
        # 视口停在 47：80 → 92（底边下 12 行）→ 104（24 行）→ 116（36 行 > 一屏）停
        assert _loads(app) == 3
        assert main_list(app).scroll_y == 47, "补货不动视口"


def test_cursor_down_near_end_loads_next_batch(fill_registry, monkeypatch) -> None:
    """键盘 ↓：光标移出视口后列表自己滚，同样在进入预取区时取下一批。"""
    _paged(monkeypatch, first=40, sizes=(2,))
    asyncio.run(_cursor_flow())


async def _cursor_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        for _ in range(30):
            await pilot.press("down")
        await _settle_fill(pilot, app, items=42)
        assert _loads(app) == 1
        assert main_list(app).index == 30, "光标照常走到头"


def test_taller_terminal_is_refilled(fill_registry, monkeypatch) -> None:
    """终端拉高：原来的行不够铺满了，补到铺满。"""
    _paged(monkeypatch, first=40, sizes=(10,) * 3)
    asyncio.run(_resize_flow())


async def _resize_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.resize_terminal(90, 100)  # 视口 97 行，已加载 80 行
        assert await settle(pilot, lambda: len(app.main.items) == 50), "改高后补货（列表改尺寸有防抖）"
        await _settle_fill(pilot, app, items=50)  # 100 行高 ≥ 97：一批就够
        assert _loads(app) == 1


# ---- 到头 / 拉空 / 失败：自动补货何时停手，Ctrl+N 仍是手动出口 ----


def test_end_is_silent_until_pressed(fill_registry, monkeypatch) -> None:
    """自动拉到头不出声、到头后不再发请求；按 Ctrl+N 才说「没有更多了」。"""
    _paged(monkeypatch, first=40, sizes=(2,))
    asyncio.run(_end_silent_flow())


async def _end_silent_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.press("end")
        await _settle_fill(pilot, app, items=42)
        view = main_list(app)
        await pilot.press("end")
        await _scroll(pilot, view, view.max_scroll_y)
        assert _loads(app) == 1, "到头后滚动不再发请求"
        assert "没有更多" not in last_notification(app), "自动到头不出声"
        assert app.sub_title == "42 条 · 42 新"

        await pilot.press("ctrl+n")
        assert last_notification(app) == "没有更多了", "按键不无声"
        assert app.sub_title == "42 条 · 没有更多了"


def test_empty_batch_halts_auto_until_retry(fill_registry, monkeypatch) -> None:
    """拉空但没到头（网慢）：自动补货停手且不出声，状态行回到计数；Ctrl+N 重试。"""
    _paged(monkeypatch, first=3, sizes=(5,) * 10, loader=BlipLoader)
    asyncio.run(_empty_flow())


async def _empty_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=3)
        assert _loads(app) == 1
        assert app.sub_title == "3 条 · 3 新", "拉空后状态行回计数，不卡在「加载更多…」"
        assert "没有更多" not in last_notification(app), "自动拉空不出声"
        for _ in range(3):
            await pilot.press("down")  # 光标移动会请求补货：停手后不再重试
        await _settle_fill(pilot, app, items=3)
        assert _loads(app) == 1, "停手后不自动重试"

        await pilot.press("ctrl+n")  # 手动重试成功：自动补货重新上膛，接着铺满
        await _settle_fill(pilot, app, items=18)
        assert _loads(app) == 4  # 拉空 1 次 + 手动 1 批 + 自动补到铺满 2 批


def test_failed_batch_halts_auto_and_reports(fill_registry, monkeypatch) -> None:
    """自动补货失败：有提示（否则列表悄悄停住像卡死），之后不再自动重试；Ctrl+N 重试。"""
    _paged(monkeypatch, first=3, sizes=(5,) * 10, loader=FlakyLoader)
    asyncio.run(_failed_flow())


async def _failed_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=3)
        assert _loads(app) == 1
        assert "加载更多失败" in app.sub_title, "状态行常驻失败"
        note = last_notification(app)
        assert "加载更多失败" in note and "模拟补货网络中断" in note, f"失败要提示，实际 {note!r}"
        for _ in range(3):
            await pilot.press("down")
        await _settle_fill(pilot, app, items=3)
        assert _loads(app) == 1, "失败后不自动重试"

        await pilot.press("ctrl+n")
        await _settle_fill(pilot, app, items=18)
        assert _loads(app) == 4 and "失败" not in app.sub_title


# ---- 限流：429 不是加载失败，冷却到点自己续上 ----


def _wait_note(note: str) -> bool:
    """冷却中按 Ctrl+N 的提示。秒数是按键那一刻的剩余冷却（约 N 秒），只认形状。"""
    return note.startswith("请求太频繁，约 ") and note.endswith(" 秒后自动重试")


def _cooling_ends_soon(app: FeedScopeApp) -> None:
    """把冷却「拨」到只剩 0.1 秒。真冷却动辄几十秒，用例等不起；走的是宿主报 429 的
    同一个入口（再来一次更短的冷却，旧定时器作废），到点仍由定时器自己触发。"""
    app.main.flow.fill.rate_limited(0.1)


def test_rate_limited_batch_cools_down_then_resumes(fill_registry, monkeypatch) -> None:
    """滚进预取区撞 429：不报「加载失败」、状态行说清是限流；冷却中按键、滚动都不发
    请求；到点补上排队的那下按键，并照预取语义连拉到离开预取区。"""
    _paged(monkeypatch, first=40, sizes=(6,) * 3, loader=ThrottledLoader)
    asyncio.run(_throttled_flow())


async def _throttled_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.press("end")
        assert await settle(
            pilot, lambda: _loads(app) == 1 and app.main.flow.fill.cooling() > 0
        ), "滚进预取区取下一批：撞 429 进冷却"
        assert app.sub_title == "40 条 · 请求太频繁，自动加载暂停", "状态行常驻：说清为什么停了"
        assert last_notification(app) == "存根 请求太频繁，30 秒后自动重试"
        assert not app.main.flow.fill.halted, "限流不是加载失败：不停手"

        await pilot.press("ctrl+n")  # 冷却中按键：不立刻重试，只说还要等多久
        assert _loads(app) == 1
        assert _wait_note(last_notification(app)), f"说还要等多久，实际 {last_notification(app)!r}"
        await _scroll(pilot, main_list(app), 40)  # 往上 7 行仍在预取区：滚动也不发请求
        assert _loads(app) == 1

        _cooling_ends_soon(app)
        assert await settle(pilot, lambda: len(app.main.items) == 58), "冷却到点自动续上，连拉到头"
        await _settle_fill(pilot, app, items=58)
        assert _loads(app) == 4, "失败 1 次 + 排队的按键 1 批 + 续拉 2 批"
        assert app.sub_title == "58 条 · 58 新", "冷却结束：状态行换回计数"
        assert app.main.flow.fill.cooling() == 0


def test_ctrl_n_rate_limited_is_deferred_to_the_end_of_cooldown(
    fill_registry, monkeypatch
) -> None:
    """手动 Ctrl+N 撞 429：同样冷却；冷却中再按只说还要等多久，到点补上那一下。"""
    _paged(monkeypatch, first=40, sizes=(2,) * 5, loader=ThrottledLoader)
    asyncio.run(_deferred_flow())


async def _deferred_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await pilot.press("ctrl+n")
        assert await settle(
            pilot, lambda: _loads(app) == 1 and app.main.flow.fill.cooling() > 0
        ), "撞 429 进冷却"
        assert last_notification(app) == "存根 请求太频繁，30 秒后自动重试"
        await pilot.press("ctrl+n")  # 冷却中再按：不立刻重试
        assert _loads(app) == 1
        assert _wait_note(last_notification(app)), f"说还要等多久，实际 {last_notification(app)!r}"

        _cooling_ends_soon(app)
        assert await settle(pilot, lambda: len(app.main.items) == 42), "到点补上排队的那下按键"
        await _settle_fill(pilot, app, items=42)
        assert _loads(app) == 2 and app.sub_title == "42 条 · 42 新"


def test_refresh_lifts_the_cooldown(fill_registry, monkeypatch) -> None:
    """冷却中按 F5：刷新成功 = 对方此刻肯给数据，新 loader 不带旧 loader 的冷却。"""
    _paged(monkeypatch, first=40, sizes=(2,) * 5, loader=ThrottledLoader)
    asyncio.run(_refresh_flow())


async def _refresh_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        old = app.main.flow.loader
        await pilot.press("ctrl+n")
        assert await settle(pilot, lambda: app.main.flow.fill.cooling() > 0), "撞 429 进冷却"

        app.main.action_refresh()
        await _settle_fill(pilot, app, items=40)
        assert app.main.flow.loader is not old and app.main.flow.fill.cooling() == 0
        assert "请求太频繁" not in app.sub_title, "状态行随新一批回到计数"


# ---- 与其他动线的交界 ----


def test_background_batch_does_not_clobber_detail_title(fill_registry, monkeypatch) -> None:
    """预取在途时进详情：加载完成不盖详情标题，回到列表看到的是新计数
    （修复前：详情标题被计数盖掉，退回后状态行卡在「加载更多…」）。"""
    _paged(monkeypatch, first=20, sizes=(2,), loader=GatedLoader)
    asyncio.run(_background_flow())


async def _background_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=20)  # 40 行高：离底 7 行，一滚就在预取区
        loader = app.main.flow.loader
        assert isinstance(loader, GatedLoader)
        await _scroll(pilot, main_list(app), 5)
        assert await settle(pilot, lambda: _busy(app)), "预取在途"
        await pilot.press("enter")
        assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered)
        loader.gate.set()
        await _settle_fill(pilot, app, items=22)
        assert app.sub_title == "存根问题标题", "后台批次完成不盖详情标题"

        await pilot.press("escape")
        assert await settle(pilot, lambda: isinstance(app.screen, MainScreen))
        await _settle_fill(pilot, app, items=22)
        assert app.sub_title == "22 条 · 22 新", "回到列表写回最新状态行"


def test_append_under_filter_keeps_viewport(fill_registry, monkeypatch) -> None:
    """过滤态下追加要整表重排：视口留在原处，不跳回选中行（滚动被劫持）。"""
    _paged(monkeypatch, first=40, sizes=(2,))
    asyncio.run(_keep_view_flow())


async def _keep_view_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        await filter_by(pilot, "标题")  # 全部命中：行集不变，但此后追加走重排
        view = main_list(app)
        await _scroll(pilot, view, 40)
        await _settle_fill(pilot, app, items=42)
        assert len(view.rows) == 42
        assert view.index == 0, "选中行不动"
        assert view.scroll_y == 40, "视口留在用户滚到的地方"


def test_unread_only_tops_up_until_filled(fill_registry, monkeypatch) -> None:
    """F4 只看未读：未读行铺不满视口就补到铺满；已铺满时换过滤态也不多发请求。"""
    _paged(monkeypatch, first=40, sizes=(6,) * 5)
    asyncio.run(_unread_only_flow())


async def _unread_only_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        for i in range(3, 40):  # 只留前三条未读：F4 后 6 行，铺不满
            app.state.mark_read("stub", f"i{i}")
        await pilot.press("f4")
        # 3 → 9 → 15 → 21 行：21 × 2 = 42 行高 ≥ 33
        assert await settle(pilot, lambda: len(main_list(app).rows) == 21), "F4 下补未读到铺满"
        await _settle_fill(pilot, app, items=58)
        assert _loads(app) == 3

        await pilot.press("f4")
        await pilot.press("f4")
        await _settle_fill(pilot, app, items=58)
        assert len(main_list(app).rows) == 21 and _loads(app) == 3, "已铺满：换过滤态不再拉"


def test_unread_only_halts_when_batch_has_no_unread(fill_registry, monkeypatch) -> None:
    """一批全被 F4 滤掉：停手，光标移动不再触发；关掉再开 F4 才再试一次。
    顺带钉住「重排途中不补货」：关 F4 的重排进行到一半时列表是半截的，不能
    被当成没铺满。"""
    _paged(monkeypatch, first=40, sizes=(6,) * 5)
    asyncio.run(_halt_in_filter_flow())


async def _halt_in_filter_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=40)
        for i in range(3, 70):  # 后面的批也全是已读
            app.state.mark_read("stub", f"i{i}")
        await pilot.press("f4")
        await _settle_fill(pilot, app, items=46)  # 取了一批，一条都进不了屏
        assert len(main_list(app).rows) == 3 and _loads(app) == 1
        for _ in range(3):
            await pilot.press("down")
        await _settle_fill(pilot, app, items=46)
        assert _loads(app) == 1, "停手后光标移动不再触发"

        await pilot.press("f4")
        await _settle_fill(pilot, app, items=46)
        assert _loads(app) == 1, "关 F4 的重排途中不补货（全量早就铺满）"

        await pilot.press("f4")
        await _settle_fill(pilot, app, items=52)
        assert _loads(app) == 2, "换一次过滤态重新上膛，只再试一批"


def test_disabling_all_sources_with_open_loader_does_not_crash(fill_registry, monkeypatch) -> None:
    """loader 没到头、列表正在预取区时 F2 停用全部源：App 不崩（空态照常指路 F2）。"""
    _paged(monkeypatch, first=20, sizes=(2,))
    asyncio.run(_disable_all_flow())


async def _disable_all_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=20)
        await pilot.press("f2")
        assert await settle(pilot, lambda: isinstance(app.screen, ManageSourcesScreen))
        await pilot.press("space")  # 停用唯一的源
        await pilot.click("#setup-confirm")
        assert await settle(pilot, lambda: not app.main.sources), "全部停用"
        assert app.is_running, "零启用不退出 App"
        assert app.sub_title == ""


def test_enabled_set_window_does_not_top_up(fill_two_registry, monkeypatch) -> None:
    """F2 保存到刷新之间有一个窗口：源列表已换新、旧 loader 还没释放。这时的补货
    会拿旧流的数据记到新流名下（全部停用时连当前源都没有，直接崩）。"""
    _paged(monkeypatch, first=20, sizes=(2,))
    asyncio.run(_window_flow())


async def _window_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=20)  # 40 行高：离底 7 行，正处在预取区
        old = app.main.flow.loader
        assert isinstance(old, PagedFeedLoader)

        # 窗口期一：只剩存根二（当前源跟着变），存根的 loader 还挂着
        app.main._rebuild_enabled(["stub2"])
        app.main.flow.fill.request(prefetch=True)  # 回到前台就是这么请求的
        await pilot.pause()
        assert old.loads == 0 and not _busy(app), "窗口期不补货"

        # 窗口期二：全部停用
        app.main._rebuild_enabled([])
        app.main.flow.fill.request(prefetch=True)
        await pilot.pause()
        assert old.loads == 0 and app.is_running

        app.main.action_refresh()  # 窗口到此为止：正常刷新会清掉旧 loader
        assert await settle(pilot, lambda: not app.main.sources and app.main.flow.loader is None)


def test_reorder_keeps_each_feeds_cache_separate(fill_two_registry, monkeypatch) -> None:
    """走真实 F2 动线改启用集：新流的缓存里只有它自己的条目。"""
    _paged(monkeypatch, first=20, sizes=(2,))
    asyncio.run(_reorder_flow())


async def _reorder_flow() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        await _settle_fill(pilot, app, items=20)
        await pilot.press("f2")
        assert await settle(pilot, lambda: isinstance(app.screen, ManageSourcesScreen))
        await pilot.press("space")  # 停用存根：只剩存根二
        await pilot.click("#setup-confirm")
        assert await settle(
            pilot, lambda: app.main.current_source.source_id == "stub2" and len(app.main.items) == 1
        )
        cached = feed_cache.load("stub2", "only")
        assert cached is not None and [it.id for it in cached] == ["i50"], "缓存不混入别的流的条目"
