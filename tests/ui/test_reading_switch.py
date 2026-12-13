"""阅读屏的换篇与滚动键（ui/screens/reading.py 与 ui/widgets.py 的 ReadingBody）。

- ←/→ 换篇：屏上有定稿内容时不清屏——旧内容压暗留着，新内容到手一次换上（中间不留
  空帧）。在途的这段时间里，对「正在读的这一篇」的动作（收藏 / 复制 / 打开 / 换已读 /
  取链接 / 加载更多 / Enter 进评论）都不做，只说一句还在加载
- 滚动键全瞬时（Textual 默认 Home / End 是 1 秒动画）；End 贴底跟随：新楼层上屏后
  视口继续贴着底，一路跟到完，用户自己再滚就不跟了
"""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from textual import events
from textual.widgets import Static

from feedscope.core.errors import SourceError
from feedscope.core.loaders import DetailLoader, StaticDetailLoader, StaticFeedLoader
from feedscope.core.models import Answer, DetailDoc, FeedItem
from feedscope.core.registry import _REGISTRY
from feedscope.ui.app import FeedScopeApp
from feedscope.ui.screens.answer import AnswerScreen
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.widgets import ReadingBody
from tests.support.stubs import (
    PagedDetailLoader,
    StubCommentsLoader,
    StubDetailLoader,
    StubSource,
    StubSourceShort,
    short_answer,
    stub_item,
)
from tests.support.tui import last_notification, main_list, settle

SIZE = (90, 36)
VIEW = 34  # 正文视口高：36 行减 Header / Footer


class SwitchSource(StubSource):
    """换篇用桩：六个可进详情的条目，详情标题带条目号。open_detail 按条目上闸（gates）、
    按条目注入失败（fail）——驱动「换篇在途」的时序。"""

    source_id = "stub_switch"
    label = "换篇桩"
    gates: ClassVar[dict[str, asyncio.Event]] = {}
    fail: ClassVar[set[str]] = set()

    async def open_feed(self, name: str) -> StaticFeedLoader:
        return StaticFeedLoader([stub_item(i, "topic") for i in range(6)])

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        if item.id in self.fail:
            raise SourceError("换篇桩 详情打开失败（HTTP 500）")
        if (gate := self.gates.get(item.id)) is not None:
            await gate.wait()
        return StaticDetailLoader(DetailDoc(title=f"第 {item.id} 篇的标题", description_md="正文。"))


@pytest.fixture()
def switch_registry():
    """只留换篇桩；闸门与失败注入每个用例从头来。"""
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    _REGISTRY[SwitchSource.source_id] = SwitchSource
    SwitchSource.gates, SwitchSource.fail = {}, set()
    try:
        yield
    finally:
        _REGISTRY.clear()
        _REGISTRY.update(saved)


class TrickleLoader(PagedDetailLoader):
    """每一批都要测试放行才到（gate 每批重新上闸）：驱动「一批批到」的时序。"""

    def __init__(self, *batches: list[Answer]) -> None:
        super().__init__(*batches)
        self.gate = asyncio.Event()

    async def load_more(self) -> list[Answer]:
        await self.gate.wait()
        self.gate = asyncio.Event()
        return await super().load_more()


def _trickle(monkeypatch) -> None:
    """详情 = 首批 24 条一行正文的回答（127 行，近四屏），之后 6 批、每批 3 条（15 行）。"""
    first = [short_answer(i) for i in range(24)]
    more = [[short_answer(24 + 3 * b + i) for i in range(3)] for b in range(6)]

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        return TrickleLoader(first, *more)

    monkeypatch.setattr(StubSourceShort, "open_detail", open_detail)


async def _open_detail(pilot, app: FeedScopeApp, items: int) -> DetailScreen:
    """进第一条的详情屏，等首载上屏、迟到的自愈重排落地。"""
    assert await settle(pilot, lambda: len(app.main.items) == items)
    await pilot.press("enter")
    assert await settle(
        pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
    ), "首载上屏"
    screen = app.screen
    assert isinstance(screen, DetailScreen)
    await asyncio.sleep(0.4)  # 首布局后的自愈重排（150ms 防抖）
    await pilot.pause()
    return screen


def _titles(screen) -> list[str]:
    return [str(w.content) for w in screen.query(".read-title")]


def _wheel_up(body: ReadingBody) -> None:
    body.post_message(events.MouseScrollUp(body, 0, 0, 0, -1, 0, False, False, False))


# ---- ←/→ 换篇：旧内容压暗留到新内容到手 ----


def test_switch_keeps_the_old_article_until_the_new_one_arrives(switch_registry) -> None:
    """在途：屏上还是上一篇（压暗），标题栏说加载中；到手：一次换上，从头读，旧的摘干净。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app, items=6)
            body = detail._body_scroll()
            assert _titles(detail) == ["第 i0 篇的标题"]
            SwitchSource.gates["i1"] = asyncio.Event()
            await pilot.press("right")
            assert detail.item.id == "i1", "字段里已经是下一篇"
            assert detail._switching and _titles(detail) == ["第 i0 篇的标题"], "屏上还是上一篇"
            assert body.has_class("switching"), "压暗"
            assert app.sub_title == "加载中…"
            assert main_list(app).index == 1, "列表选中跟着走"
            assert detail.query(".tail-line"), "尾行留在旧内容里一起等"

            SwitchSource.gates["i1"].set()
            assert await settle(pilot, lambda: not detail._switching and detail._rendered)
            await pilot.pause()
            assert _titles(detail) == ["第 i1 篇的标题"], "新内容换上"
            assert not body.has_class("switching")
            assert body.scroll_y == 0, "新内容从头读"
            assert app.sub_title == "第 i1 篇的标题"

            await pilot.press("left")  # 不用等网络的换篇：同一帧里就换完
            assert detail._rendered and detail.item.id == "i0"
            assert _titles(detail) == ["第 i0 篇的标题"]

    asyncio.run(run())


def test_keys_that_act_on_the_article_wait_while_switching(
    switch_registry, monkeypatch, opened
) -> None:
    """换篇在途：屏上是上一篇、字段里是下一篇——收藏 / 复制 / 打开 / 换已读 / 取链接 /
    加载更多 / Enter 进评论，做的都是「屏上看不见的那一篇」，一律不做。换篇键本身不受限
    （连按就是连换，见下一条）。"""
    copied: list[str] = []
    monkeypatch.setattr(FeedScopeApp, "copy_to_clipboard", lambda self, text: copied.append(text))

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app, items=6)
            SwitchSource.gates["i1"] = asyncio.Event()
            await pilot.press("right")
            assert detail._switching
            source = detail.item.source
            assert app.state.is_read(source, "i1"), "换篇本身「打开即已读」"

            for key in ("ctrl+f", "ctrl+y", "ctrl+o", "ctrl+r", "ctrl+g", "ctrl+n", "enter"):
                await pilot.press(key)
                assert app.screen is detail, f"{key} 没换屏"
                assert last_notification(app) == "内容还在加载", f"{key}：说一句还在加载"
            assert not app.state.is_fav(source, "i1"), "没收藏下一篇"
            assert not app.state.is_fav(source, "i0"), "没动上一篇"
            assert copied == [] and opened == [], "没复制、没开浏览器"
            assert app.state.is_read(source, "i1"), "已读态没被动"
            assert detail.loader is None, "加载更多没被当成重试发出去"

            SwitchSource.gates["i1"].set()
            assert await settle(pilot, lambda: detail._rendered and not detail._switching)
            await pilot.press("ctrl+f")  # 到手之后照常
            assert app.state.is_fav(source, "i1")

    asyncio.run(run())


def test_switching_twice_quickly_keeps_the_old_article_and_lands_two_ahead(switch_registry) -> None:
    """连按两下 →：中间那篇还没到就又被换掉——最早那篇的旧内容照旧留着（不退回空白），
    屏蔽不解除，最后落在两步之外的那篇上。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app, items=6)
            body = detail._body_scroll()
            SwitchSource.gates["i1"] = asyncio.Event()
            SwitchSource.gates["i2"] = asyncio.Event()
            await pilot.press("right")
            await pilot.press("right")
            await pilot.pause()
            assert detail.item.id == "i2" and detail._switching
            assert _titles(detail) == ["第 i0 篇的标题"], "旧内容还在"
            assert body.has_class("switching")
            await pilot.press("ctrl+f")
            assert not app.state.is_fav(detail.item.source, "i2"), "屏蔽仍在"

            SwitchSource.gates["i2"].set()
            assert await settle(pilot, lambda: detail._rendered and not detail._switching)
            assert _titles(detail) == ["第 i2 篇的标题"]
            SwitchSource.gates["i1"].set()  # 被取代的那篇的闸此刻才开
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert _titles(detail) == ["第 i2 篇的标题"], "被取代的那篇不换上"
            assert main_list(app).index == 2

    asyncio.run(run())


def test_failed_switch_replaces_the_old_article_and_retry_takes_its_place(switch_registry) -> None:
    """换篇失败：失败行换掉压暗的旧内容（不留一篇读不了的）；Ctrl+N 重试时「加载中」顶替
    失败行，到手后正常上屏。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app, items=6)
            body = detail._body_scroll()
            SwitchSource.fail.add("i1")
            await pilot.press("right")
            assert await settle(pilot, lambda: not detail._switching)
            assert not detail.query(".read-title"), "旧内容被换掉"
            line = detail.query_one(".read-status", Static)
            assert "Ctrl+N" in str(line.content) and "加载失败" in app.sub_title
            assert not body.has_class("switching")
            assert detail.loader is None and not detail._rendered

            SwitchSource.fail.clear()
            SwitchSource.gates["i1"] = asyncio.Event()
            await pilot.press("ctrl+n")  # 原地重试
            assert await settle(pilot, lambda: detail.query("#detail-loading"))
            await pilot.pause()
            assert not detail.query(".read-status"), "失败行被「加载中」顶替"
            assert len(body.children) == 1
            SwitchSource.gates["i1"].set()
            assert await settle(pilot, lambda: detail._rendered)
            assert _titles(detail) == ["第 i1 篇的标题"] and "失败" not in app.sub_title

    asyncio.run(run())


def test_escape_during_a_switch_leaves_cleanly(switch_registry) -> None:
    """换篇在途按 Esc：正常回列表，迟到的首载不炸；再进来是新的一屏。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            detail = await _open_detail(pilot, app, items=6)
            SwitchSource.gates["i1"] = asyncio.Event()
            await pilot.press("right")
            assert detail._switching
            await pilot.press("escape")
            assert await settle(pilot, lambda: app.screen is app.main)
            SwitchSource.gates["i1"].set()
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert app.screen is app.main and app.is_running

            await pilot.press("enter")  # 列表选中已跟着走到 i1
            assert await settle(
                pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen._rendered
            )
            assert _titles(app.screen) == ["第 i1 篇的标题"]

    asyncio.run(run())


def test_answer_screen_switches_floor_in_one_frame(stub_registry) -> None:
    """回答屏 ←/→ 换楼层不用等网络：旧内容不压暗一帧，新内容一帧换上，屏上只有一个标题。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            await _open_detail(pilot, app, items=3)
            await pilot.press("enter")  # 视口在顶部：Enter 进回答 1
            assert await settle(pilot, lambda: isinstance(app.screen, AnswerScreen))
            answer = app.screen
            assert isinstance(answer, AnswerScreen)
            assert await settle(pilot, lambda: answer.loader is not None)
            await asyncio.sleep(0.4)
            await pilot.pause()
            body = answer._body_scroll()
            dimmed: list[tuple[str, ...]] = []
            inner = body.add_class
            body.add_class = lambda *names: (dimmed.append(names), inner(*names))  # type: ignore[method-assign]

            before = _titles(answer)
            await pilot.press("right")
            await pilot.pause()
            assert answer.index == 1 and not answer._switching
            assert len(_titles(answer)) == 1 and _titles(answer) != before, "新内容换上，旧的摘掉"
            assert not any("switching" in names for names in dimmed), "没压暗过"

    asyncio.run(run())


def test_switching_floor_while_comments_load_leaves_one_status_line(
    stub_registry, monkeypatch
) -> None:
    """评论还在加载时按 → 换楼层：屏上压暗的旧内容里有一行「评论加载中」占位，新内容
    自己也带一行——两行并存的那一帧不能撞 id（修复前撞 DuplicateIds，异常冒出
    run_test，整个 TUI 退出）。所以状态行不带 id，寻址走类名。"""
    gate = asyncio.Event()
    inner = StubDetailLoader.open_comments

    async def gated(self, index: int) -> StubCommentsLoader:
        await gate.wait()
        return await inner(self, index)

    monkeypatch.setattr(StubDetailLoader, "open_comments", gated)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            await _open_detail(pilot, app, items=3)
            await pilot.press("enter")
            answer = app.screen
            assert await settle(
                pilot, lambda: isinstance(answer, AnswerScreen) and answer._rendered
            ), "回答屏上屏"
            assert isinstance(answer, AnswerScreen)
            assert answer.loader is None, "评论还在加载（闸门没放行）"
            assert len(answer.query(".cm-status")) == 1, "占位行在屏上"

            await pilot.press("right")
            assert answer.index == 1 and not answer._switching
            await asyncio.sleep(0.4)  # 旧内容的摘除是异步落地的
            await pilot.pause()
            assert len(_titles(answer)) == 1 and len(answer.query(".cm-status")) == 1, (
                "换上来的新内容带着自己那一行占位，旧内容的摘掉了"
            )

            gate.set()
            assert await settle(pilot, lambda: answer.loader is not None), "评论到了"
            await asyncio.sleep(0.4)
            await pilot.pause()
            assert not answer.query(".cm-status"), "评论上屏后占位行摘掉"

    asyncio.run(run())


def test_switching_floor_after_comments_failed_to_load(stub_registry, monkeypatch) -> None:
    """评论首载失败的失败行与加载占位是同一个寻址类名：带着它换楼层同样不能撞。"""
    calls = {"n": 0}

    async def flaky(self, index: int) -> StubCommentsLoader:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SourceError("评论接口 403")
        return StubCommentsLoader()

    monkeypatch.setattr(StubDetailLoader, "open_comments", flaky)

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            await _open_detail(pilot, app, items=3)
            await pilot.press("enter")
            answer = app.screen
            assert await settle(pilot, lambda: isinstance(answer, AnswerScreen))
            assert isinstance(answer, AnswerScreen)
            assert await settle(pilot, lambda: answer._comments_error is not None), "首载失败"
            failed = str(answer.query_one(".cm-status", Static).content)
            assert "评论加载失败" in failed

            await pilot.press("right")
            assert answer.index == 1 and not answer._switching
            assert await settle(pilot, lambda: answer.loader is not None), "下一层的评论照常加载"
            assert calls["n"] == 2 and answer._comments_error is None

    asyncio.run(run())


# ---- 滚动键：瞬时、End 贴底跟随 ----


def test_end_follows_new_floors_until_you_scroll(short_registry, monkeypatch) -> None:
    """End 之后新加载的楼层上屏，视口继续贴着底——连着两批都跟；用户自己往上滚就不再跟。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            _trickle(monkeypatch)
            detail = await _open_detail(pilot, app, items=3)
            loader = detail.loader
            assert isinstance(loader, TrickleLoader) and loader.loads == 0, "夹具：顶部不在预取区"
            body = detail._body_scroll()
            await pilot.press("end")
            assert body.scroll_y == body.max_scroll_y and body.stick_to_end

            for floors in (27, 30):  # 两批接连到：每批上屏、排版完，视口都还在底上
                assert await settle(pilot, lambda: detail.fill.busy), "贴着底：下一批在途"
                before = body.max_scroll_y
                loader.gate.set()
                assert await settle(pilot, lambda n=floors: len(detail.query(".floor-head")) == n)
                assert await settle(pilot, lambda b=before: body.max_scroll_y > b), "新楼层排版出来"
                assert body.scroll_y == body.max_scroll_y, "跟着贴到底"

            _wheel_up(body)
            assert await settle(pilot, lambda: body.scroll_y < body.max_scroll_y), "往上滚了"
            assert not body.stick_to_end
            assert await settle(pilot, lambda: detail.fill.busy), "还在预取区：又取一批"
            parked, grown = body.scroll_y, body.max_scroll_y
            loader.gate.set()
            assert await settle(pilot, lambda: len(detail.query(".floor-head")) == 33)
            assert await settle(pilot, lambda: body.max_scroll_y > grown), "新楼层排版出来"
            assert body.scroll_y == parked < body.max_scroll_y, "离开底之后：新楼层接在下面，视口不动"

    asyncio.run(run())


def test_reading_scroll_keys_are_instant(short_registry, monkeypatch) -> None:
    """Home / End / PgUp / PgDn 调用返回时就到位（Textual 默认 Home / End 是 1 秒动画）；
    同一帧里连按两次翻页各翻一屏；键位落到同一组动作上。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            _trickle(monkeypatch)
            detail = await _open_detail(pilot, app, items=3)
            body = detail._body_scroll()
            assert body.has_focus and body.scrollable_content_region.height == VIEW
            assert body.max_scroll_y >= 2 * VIEW, "夹具：至少三屏"

            body.action_page_down()
            assert body.scroll_y == VIEW, "调用返回时已到位"
            body.action_page_down()  # 同一帧里再翻一页
            assert body.scroll_y == 2 * VIEW
            body.action_page_up()
            assert body.scroll_y == VIEW
            body.action_page_end()
            assert body.scroll_y == body.max_scroll_y
            body.action_page_home()
            assert body.scroll_y == 0
            body.action_line_down()
            assert body.scroll_y == 1

            await pilot.press("home")  # 键位落到同一组动作上
            assert body.scroll_y == 0
            await pilot.press("pagedown")
            assert body.scroll_y == VIEW

    asyncio.run(run())
