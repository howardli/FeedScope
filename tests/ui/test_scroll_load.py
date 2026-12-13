"""ScrollLoad 引擎的单元测试（不起 TUI）：宿主只是一个记内容的假对象。

判定、连拉、停手、手动出口的排队、等在途收尾，以及节流与限流冷却（批间隔、
429 → 冷却 → 到点续上）都在这里验——引擎是主列表、详情屏楼层、回答屏评论三处
共用的那一台，行为只在这里钉一次。接到具体屏上的行为（首批铺满、滚动预取、
重排互斥、前台判定、限流提示）在 test_auto_fill.py（主列表）与
test_reading_fill.py（阅读屏）。
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from feedscope.core.errors import SourceError
from feedscope.ui import scroll_load
from feedscope.ui.scroll_load import ScrollLoad, cooldown_for


class FakeHost:
    """假宿主：每次 take_batch 给一批行（None = 这批没进展），行数累进 content。

    batches 取完 = 到头；loadable 是 can_load 的返回值（用例中途翻它，模拟换
    目标 / 重排开始）。view 是滚动容器的替身——settle 见容器没有子部件直接走。
    """

    def __init__(
        self, batches: list[int | None], *, content: int = 0, view: int = 34, scroll_y: float = 0.0
    ) -> None:
        self.batches = list(batches)
        self.content = content
        self.loadable = True
        self.takes = 0
        self.auto_flags: list[bool] = []
        self.no_more_calls = 0
        self.remote = True  # remote_pages 的返回值（False = 内存切片，翻页不发请求）
        self.cooled_calls = 0
        self.pends: list[bool] = []  # batch_pending 收到的 auto
        self.view = SimpleNamespace(children=[], size=SimpleNamespace(height=view), scroll_y=scroll_y)

    def container(self) -> SimpleNamespace:
        return self.view

    def remote_pages(self) -> bool:
        return self.remote

    async def batch_pending(self, *, auto: bool) -> None:
        self.pends.append(auto)

    async def cooled_down(self) -> None:
        self.cooled_calls += 1

    def can_load(self) -> bool:
        return self.loadable

    def exhausted(self) -> bool:
        return not self.batches

    def content_height(self) -> int:
        return self.content

    async def take_batch(self, *, auto: bool) -> bool:
        self.takes += 1
        self.auto_flags.append(auto)
        rows = self.batches.pop(0)
        if rows is None:
            return False
        self.content += rows
        return True

    def no_more(self) -> None:
        self.no_more_calls += 1


class Gated(FakeHost):
    """每次取数先过一道闸：第 n 批等 gates[n]（没有闸的直接过）。"""

    def __init__(self, batches, gates, **kwargs) -> None:
        super().__init__(batches, **kwargs)
        self.gates = gates

    async def take_batch(self, *, auto: bool) -> bool:
        if self.gates:
            await self.gates.pop(0).wait()
        return await super().take_batch(auto=auto)


class FakeOwner:
    """宿主屏的替身：在前台（app.screen 就是自己）；起 worker、排定时器、发通知只记账。"""

    def __init__(self) -> None:
        self.app = SimpleNamespace(screen=self)
        self.started = 0  # 起了几轮
        self.timers: list[tuple[float, Callable[[], Any]]] = []  # (延迟, 到点回调)
        self.stopped = 0
        self.notes: list[str] = []

    def run_worker(self, work, *, name: str, group: str) -> None:
        self.started += 1

    def set_timer(self, delay: float, callback: Callable[[], Any]) -> SimpleNamespace:
        self.timers.append((delay, callback))
        return SimpleNamespace(stop=lambda: setattr(self, "stopped", self.stopped + 1))

    def notify(self, msg: str, **kwargs) -> None:
        self.notes.append(msg)


def _engine(host: FakeHost) -> ScrollLoad:
    return ScrollLoad(host, None, group="test")  # owner 只在起 worker 时用到，这里不起


def test_keeps_taking_until_the_viewport_is_full() -> None:
    host = FakeHost([10, 10, 10, 10], content=8, view=34)

    async def run() -> None:
        await _engine(host).load()

    asyncio.run(run())
    # 8 行铺不满 → 18 → 28 → 38 才停：取了三批，第四批留着（铺满之后不多拉）
    assert host.content == 38
    assert len(host.batches) == 1
    assert host.auto_flags == [False, True, True], "首批按触发方式，续拉都是自动"


def test_exact_fit_is_topped_up_until_the_view_can_scroll() -> None:
    """正好铺满（内容高 == 视口高）时视口滚不动：滚动事件永远不发、光标走到末行也没有
    滚动，滚动预取没有触发源。所以正好铺满按没铺满算，再取一批让内容溢出视口；本来就
    没有那么多的（到头）不多发请求。"""
    host = FakeHost([10, 2, 10], content=0, view=10)

    asyncio.run(_engine(host).load(auto=True))

    assert host.content == 12 and host.takes == 2, "正好铺满后再取一批，内容溢出视口"

    host = FakeHost([10], content=0, view=10)
    asyncio.run(_engine(host).load(auto=True))
    assert host.content == 10 and host.takes == 1, "到头了：不多发请求"


def test_prefetch_keeps_a_screen_of_runway() -> None:
    # 离底 6 行（60 - 20 - 34），在预取区里：取一批后还差，再取一批就出了预取区
    host = FakeHost([10, 30], content=60, view=34, scroll_y=20)

    async def run() -> None:
        await _engine(host).load(auto=True, prefetch=True)

    asyncio.run(run())
    assert host.content == 100, "取到离底超过一屏为止"
    assert host.takes == 2

    # 起不起一轮由 request 按 needs 判（前台判定要有 App，这里直接量判据）：
    # 同一份几何，带预取语义才取，不带就是「铺满了」
    quiet = _engine(FakeHost([10], content=60, view=34, scroll_y=20))
    assert quiet.needs(prefetch=True), "离底 6 行：进了预取区"
    assert not quiet.needs(), "没有预取语义：铺满了就不取"


def test_no_progress_halts_and_resume_rearms() -> None:
    host = FakeHost([None, 10], content=8, view=34)
    engine = _engine(host)

    async def run() -> None:
        await engine.load(auto=True)
        assert engine.halted, "一批没进展：自动补货停手"
        assert not engine.busy, "收尾后在途标记清掉"
        engine.resume()
        assert not engine.halted
        await engine.load(auto=True)

    asyncio.run(run())
    assert host.content == 18 and host.takes == 2


def test_exhausted_or_unloadable_hosts_take_nothing() -> None:
    done = FakeHost([], content=5, view=34)
    gone = FakeHost([10], content=5, view=34)
    gone.loadable = False
    done_engine, gone_engine = _engine(done), _engine(gone)

    async def run() -> None:
        await done_engine.load(auto=True)
        await gone_engine.load(auto=True)

    asyncio.run(run())
    assert done.takes == 0 and not done_engine.halted, "到头不是停手"
    assert gone.takes == 0


def test_rounds_are_capped() -> None:
    # 一批只来一行、又永远不到头：一轮最多「首批 + 连拉 10 批」，到顶就停
    host = FakeHost([1] * 100, content=0, view=34)
    engine = _engine(host)

    async def run() -> None:
        await engine.load(auto=True)

    asyncio.run(run())
    assert host.content == 11
    assert len(host.batches) == 89
    assert not engine.halted, "到轮数上限不是失败：不停手，下一次滚动接着续"


def test_loop_stops_once_the_host_cannot_load() -> None:
    class Flips(FakeHost):
        async def take_batch(self, *, auto: bool) -> bool:
            ok = await super().take_batch(auto=auto)
            self.loadable = False  # 取完第一批宿主就不能再取了（换目标 / 开始重排）
            return ok

    host = Flips([10, 10, 10], content=0, view=34)

    async def run() -> None:
        await _engine(host).load()

    asyncio.run(run())
    assert host.takes == 1 and host.content == 10


def test_manual_exits(monkeypatch) -> None:
    started: list[tuple[bool, bool]] = []
    monkeypatch.setattr(
        ScrollLoad, "_start", lambda self, *, auto, prefetch: started.append((auto, prefetch))
    )

    # 停手过（上一轮自动补货失败）：手动按键照常起一轮（上膛在那一轮开头）
    engine = _engine(FakeHost([10], content=8, view=34))
    engine._halted = True
    engine.manual()
    assert started == [(False, False)]

    # 到头了：不起一轮，让宿主出个声
    done_host = FakeHost([])
    _engine(done_host).manual()
    assert done_host.no_more_calls == 1
    assert started == [(False, False)]

    # 宿主此刻不能取（换目标窗口 / 重排中）：什么都不做
    gone_host = FakeHost([10])
    gone_host.loadable = False
    _engine(gone_host).manual()
    assert gone_host.takes == 0 and gone_host.no_more_calls == 0

    # 在途的一轮就是在取：不打断，只记一笔（连按也只记一次）
    busy = _engine(FakeHost([10]))
    busy._run = object()
    busy.manual()
    busy.manual()
    assert started == [(False, False)]
    assert busy._queued is True


def test_queued_manual_runs_in_the_same_round() -> None:
    """在途时按 Ctrl+N：这一轮跑完接着取一批，且在同一个 worker 里续——
    在途标记不松，等它的 wait_idle 不会在两批之间放人过去。"""
    first, second = asyncio.Event(), asyncio.Event()
    # 一批就超过一屏：正好铺满不算铺满（视口滚不动时要多取一批，见 needs_more）
    host = Gated([12, 10], [first, second], content=0, view=10)
    engine = ScrollLoad(host, None, group="test")

    async def run() -> None:
        round_task = asyncio.create_task(engine.load(auto=True))
        while len(host.gates) > 1:  # 第一批取走了第一道闸 = 它正卡在闸上
            await asyncio.sleep(0)
        assert engine.busy and host.takes == 0, "第一批卡在闸上"
        idle = asyncio.create_task(engine.wait_idle())
        engine.manual()
        engine.manual()  # 连按两次：只续一批

        first.set()  # 放第一批：超过一屏，本该收尾——但排了队，接着取
        while host.gates:  # 第二道闸被取走 = 排队的那一批已经在取了
            await asyncio.sleep(0)
        assert host.takes == 1 and engine.busy, "排队的手动一批在同一个 worker 里续上了"
        assert not idle.done(), "第二批在途：wait_idle 还得等"

        second.set()
        await asyncio.wait_for(round_task, 1)
        await asyncio.wait_for(idle, 1)
        assert host.takes == 2 and not engine.busy
        assert host.auto_flags == [True, False], "续的那批是手动语义"

    asyncio.run(run())


def test_queued_manual_at_the_end_answers_no_more() -> None:
    """在途的那批正好取尽：排队的那一下按键成了「到头」——给反馈，不再取。"""
    gate = asyncio.Event()
    host = Gated([12], [gate], content=0, view=10)  # 一批就超过一屏

    async def run() -> None:
        engine = ScrollLoad(host, None, group="test")
        round_task = asyncio.create_task(engine.load(auto=True))
        while host.gates:  # 那一批取走了闸 = 它正卡在闸上
            await asyncio.sleep(0)
        engine.manual()
        gate.set()
        await asyncio.wait_for(round_task, 1)
        assert host.takes == 1 and host.no_more_calls == 1

    asyncio.run(run())


def test_queued_ctrl_n_survives_a_failed_batch() -> None:
    """在途的那批普通失败（没被限流）：排队的 Ctrl+N 不丢——反馈照给（宿主的事），
    同一轮里接着再取一批；再失败就停手，不会没完没了。"""
    gate = asyncio.Event()
    host = Gated([None, 10], [gate], content=0, view=10)
    engine = ScrollLoad(host, None, group="test")

    async def run() -> None:
        task = asyncio.create_task(engine.load(auto=True))
        while host.gates:  # 第一批卡在闸上
            await asyncio.sleep(0)
        engine.manual()
        gate.set()  # 这一批失败
        await asyncio.wait_for(task, 1)

    asyncio.run(run())
    assert host.takes == 2 and host.auto_flags == [True, False], "排队的那下按键接着取了一批"
    assert host.content == 10 and not engine.halted and not engine.busy

    # 连排队的重试也失败：取过两次就停，没有第三下
    gate = asyncio.Event()
    host = Gated([None, None], [gate], content=0, view=10)
    engine = ScrollLoad(host, None, group="test")

    async def run_again() -> None:
        task = asyncio.create_task(engine.load(auto=True))
        while host.gates:  # 第一批卡在闸上
            await asyncio.sleep(0)
        engine.manual()
        gate.set()  # 重试的那一批没有闸，直接失败
        await asyncio.wait_for(task, 1)

    asyncio.run(run_again())
    assert host.takes == 2 and engine.halted and not engine.busy, "重试也失败：停手，等下一次按键"


def test_prefetch_request_during_a_run_is_not_lost() -> None:
    """不带预取语义的一轮在途（首屏攒批）时滚进了预取区：这次触发不能丢——在途那轮
    收尾的那次判定按预取量。修复前 request 见在途直接返回，用户停在预取区里却没有
    东西在加载，要等下一次滚动才动。"""
    # 一批 12 行超过视口 10 行（正好铺满不算铺满）；离底 2 行 = 在预取区里
    host = Gated([10, 10], [], content=0, view=10)
    engine = ScrollLoad(host, FakeOwner(), group="test")

    async def run(triggered: bool) -> int:
        host.batches, host.content, host.takes = [12, 10], 0, 0
        gate = asyncio.Event()
        host.gates = [gate]
        task = asyncio.create_task(engine.load(auto=True))  # 触发它的是「没铺满」
        while host.gates:  # 第一批卡在闸上
            await asyncio.sleep(0)
        if triggered:
            engine.request(prefetch=True)  # 第一批还在途：用户滚到了底
        gate.set()
        await asyncio.wait_for(task, 1)
        return host.takes

    assert asyncio.run(run(triggered=True)) == 2, "收尾那次判定按预取量：接着取了一批"
    assert asyncio.run(run(triggered=False)) == 1, "没有预取触发：超过一屏就收尾（判定没被放宽）"
    assert not engine._pending_prefetch, "记下的触发随那一轮作废，不留给下一轮"


# ---- 节流：相邻两批自动请求的最小间隔 ----


def _record_takes(host: FakeHost) -> list[float]:
    """给宿主的 take_batch 记下每次发起的时刻。"""
    stamps: list[float] = []
    inner = host.take_batch

    async def stamped(*, auto: bool) -> bool:
        stamps.append(time.monotonic())
        return await inner(auto=auto)

    host.take_batch = stamped
    return stamps


def _spy_sleeps(monkeypatch) -> list[float]:
    """记下引擎为节流睡了几秒（只记正数：0 秒的让行不算等）。"""
    waits: list[float] = []
    real = asyncio.sleep

    async def spy(delay: float) -> None:
        if delay > 0:
            waits.append(delay)
        await real(delay)

    monkeypatch.setattr(asyncio, "sleep", spy)
    return waits


def test_auto_batches_keep_a_minimum_interval(monkeypatch) -> None:
    """连拉的相邻两批至少隔 AUTO_BATCH_INTERVAL；触发的那一批不等（点了就得动）。"""
    monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 0.05)
    waits = _spy_sleeps(monkeypatch)
    host = FakeHost([10] * 4, content=0, view=34)
    stamps = _record_takes(host)

    asyncio.run(_engine(host).load(auto=True))

    assert len(stamps) == 4, "10 → 20 → 30 → 40：四批才铺满 34 行"
    gaps = [b - a for a, b in itertools.pairwise(stamps)]
    assert all(gap >= 0.045 for gap in gaps), f"自动批之间要等够间隔，实际 {gaps}"
    assert len(waits) == 3 and all(0 < wait <= 0.05 for wait in waits), "等的是间隔的余下部分"


def test_pending_is_announced_before_the_interval_wait(monkeypatch) -> None:
    """「在途」要在等间隔之前告诉宿主：滚到底之后立刻亮加载提示，而不是等间隔
    走完才亮——那等于先愣一秒多。"""
    events: list[str] = []

    class Host(FakeHost):
        async def batch_pending(self, *, auto: bool) -> None:
            events.append("pending")

        async def take_batch(self, *, auto: bool) -> bool:
            events.append("take")
            return await super().take_batch(auto=auto)

    real = asyncio.sleep

    async def spy(delay: float) -> None:  # 只记不睡：间隔是 5 秒
        if delay > 0:
            events.append("wait")
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", spy)
    monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 5)
    host = Host([10, 10], content=40, view=34)  # 已铺满：load 仍会取触发的那一批
    engine = _engine(host)

    asyncio.run(engine.load())  # 触发批：不等人，也不用等间隔
    assert events == ["pending", "take"]

    events.clear()
    asyncio.run(engine.load(auto=True))  # 紧接着的自动批：在途 → 等间隔 → 取
    assert events == ["pending", "wait", "take"]


def test_manual_and_in_memory_batches_are_not_throttled(monkeypatch) -> None:
    """手动 Ctrl+N 是人的节奏，翻页不发请求的 loader 不欠谁——这两样都不等。"""
    monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 0.05)
    waits = _spy_sleeps(monkeypatch)
    host = FakeHost([10] * 8, content=40, view=34)  # 已铺满：load 仍会取触发的那一批
    engine = _engine(host)
    asyncio.run(engine.load())  # 触发即手动
    assert host.takes == 1 and waits == []

    asyncio.run(engine.load(auto=True))  # 手动那批刚发出去：接着的自动批要跟它拉开间隔
    assert host.takes == 2 and len(waits) == 1

    host = FakeHost([10] * 8, content=0, view=34)
    engine = _engine(host)
    asyncio.run(engine.load(auto=True))
    assert len(waits) == 4, "翻页发请求的 loader：连拉要等"

    host.remote = False  # 同一个引擎、上一批刚发出去：换成内存切片的 loader
    host.content = 0
    asyncio.run(engine.load(auto=True))
    assert host.takes == 8 and len(waits) == 4, "翻页不发请求：连拉不再等"


def test_reset_clears_the_batch_interval(monkeypatch) -> None:
    """换了 loader（reset：刷新 / 换目标）：紧跟新首批的那一批补货不等上一个 loader
    留下的批间隔——首屏尽快出来（见 AUTO_BATCH_INTERVAL 的「紧跟首载的第一批不等」）。"""
    monkeypatch.setattr(scroll_load, "AUTO_BATCH_INTERVAL", 5)
    waits: list[float] = []
    real = asyncio.sleep

    async def spy(delay: float) -> None:  # 只记不睡：间隔是 5 秒
        if delay > 0:
            waits.append(delay)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", spy)
    host = FakeHost([10] * 4, content=40, view=34)  # 已铺满：load 仍会取触发的那一批
    engine = ScrollLoad(host, FakeOwner(), group="test")
    asyncio.run(engine.load())  # 上一个 loader 的一批刚发出去
    assert host.takes == 1 and waits == []

    engine.reset()  # 换了 loader
    asyncio.run(engine.load(auto=True))
    assert host.takes == 2 and waits == [], "新 loader 的第一批补货立刻发"

    asyncio.run(engine.load(auto=True))  # 同一个 loader 的下一批：间隔照旧要等
    assert host.takes == 3 and len(waits) == 1


# ---- 限流冷却：429 不是失败，是对方让等 ----


def test_cooldown_for_only_recognizes_429_source_errors() -> None:
    """只认结构化 status（消息文本不参与）；Retry-After 夹在 [下限, 上限] 里。"""
    assert cooldown_for(RuntimeError("HTTP 429")) is None
    assert cooldown_for(SourceError("x", status=500)) is None
    assert cooldown_for(SourceError("x")) is None, "没带状态码的源侧失败不是限流"

    def rate_limited(retry_after: float | None) -> float:
        return cooldown_for(SourceError("x", status=429, retry_after=retry_after))  # type: ignore

    assert rate_limited(None) == scroll_load.RATE_LIMIT_COOLDOWN, "没给 Retry-After：固定冷却"
    assert rate_limited(42) == 42, "对方说了多久就多久"
    assert rate_limited(1) == 5, "给得太短等于没冷却"
    assert rate_limited(3600) == 600, "给得离谱也不能让加载功能瘫掉"


def test_rate_limited_batch_cools_down_instead_of_halting() -> None:
    """一批撞上 429：不算「没进展」——那是对方让等，不是坏了；冷却到点要自己续上。"""

    class Throttled(FakeHost):
        engine: ScrollLoad

        async def take_batch(self, *, auto: bool) -> bool:
            self.takes += 1
            self.engine.rate_limited(30)  # 宿主在取数里认出 429（见 FeedFlow._fetch_batch）
            return False

    host = Throttled([10], content=8, view=34)
    engine = ScrollLoad(host, FakeOwner(), group="test")
    host.engine = engine

    asyncio.run(engine.load(auto=True))

    assert host.takes == 1 and not engine.busy
    assert engine.cooling() > 29
    assert not engine.halted, "被限流的那批不置停手标记：冷却到点引擎自己续上"


def test_cooling_blocks_requests_and_defers_manual() -> None:
    """冷却中不补货，Ctrl+N 也不立刻重试（只说还要等多久）；到点先让宿主撤提示，
    再补上排队的那下按键——没人按键就按几何自己续。"""
    owner = FakeOwner()
    host = FakeHost([10] * 5, content=8, view=34)  # 没铺满：不在冷却中的话 request 会起一轮
    engine = ScrollLoad(host, owner, group="test")

    engine.rate_limited(30)
    assert [delay for delay, _ in owner.timers] == [30], "冷却时长原样交给定时器"
    engine.request()
    assert owner.started == 0, "冷却中不补货"
    engine.manual()
    assert owner.started == 0, "冷却中 Ctrl+N 不立刻重试"
    assert "30" in owner.notes[-1], "告诉用户还要等多久"

    engine._cool_until = 0.0  # 时间走到点
    asyncio.run(owner.timers[0][1]())
    assert host.cooled_calls == 1, "到点先让宿主撤掉冷却提示"
    assert owner.started == 1, "排队的那下 Ctrl+N 到点补上"

    engine.rate_limited(30)
    engine._cool_until = 0.0
    asyncio.run(owner.timers[1][1]())
    assert owner.started == 2 and host.cooled_calls == 2, "没人按键：到点按几何自己续上"

    # 到点前又被限了一轮：旧定时器作废，它迟到的回调什么都不做
    engine.rate_limited(30)
    stale = owner.timers[2][1]
    engine.rate_limited(30)
    engine._cool_until = 0.0
    asyncio.run(stale())
    assert owner.started == 2 and host.cooled_calls == 2, "作废的回调不续上"
    asyncio.run(owner.timers[3][1]())
    assert owner.started == 3


def test_ctrl_n_pressed_before_the_rejected_batch_lands_is_deferred_too() -> None:
    """在途的那批还没回来就按了 Ctrl+N，结果那批被拒（429）：按键不丢，排到冷却到点。"""
    owner = FakeOwner()

    class Throttled(FakeHost):
        gate = asyncio.Event()

        async def take_batch(self, *, auto: bool) -> bool:
            self.takes += 1
            await self.gate.wait()
            engine.rate_limited(30)
            return False

    host = Throttled([10], content=40, view=34)  # 已铺满：没有排队的按键的话到点不会取
    engine = ScrollLoad(host, owner, group="test")

    async def run() -> None:
        task = asyncio.create_task(engine.load(auto=True))
        await asyncio.sleep(0)  # 那一批卡在闸上
        engine.manual()
        host.gate.set()
        await task

    asyncio.run(run())
    assert host.takes == 1 and engine.cooling() > 0 and not engine.halted

    engine._cool_until = 0.0
    asyncio.run(owner.timers[0][1]())
    assert owner.started == 1, "到点补上排队的按键"


def test_deferred_ctrl_n_is_dropped_when_the_screen_gets_covered() -> None:
    """冷却中按了 Ctrl+N，到点前用户开进了阅读屏：排队的那一下不再执行——同 request，
    没人看着的列表不取（不往刚被限流的站点发请求，提示也不弹到人家正在读的屏上）；
    回前台的 ScreenResume 会再请求。宿主的冷却提示照撤。"""
    owner = FakeOwner()
    host = FakeHost([10] * 5, content=8, view=34)
    engine = ScrollLoad(host, owner, group="test")
    engine.rate_limited(30)
    engine.manual()  # 冷却中按键：排到到点
    assert owner.started == 0
    owner.app.screen = object()  # 到点前：别的屏盖了上来
    engine._cool_until = 0.0
    asyncio.run(owner.timers[0][1]())
    assert host.cooled_calls == 1, "宿主的冷却提示照撤"
    assert owner.started == 0, "屏被盖住：排队的那下不执行"

    owner.app.screen = owner  # 回到前台：没人按键的话按几何自己续（request 的规矩）
    engine.rate_limited(30)
    engine._cool_until = 0.0
    asyncio.run(owner.timers[1][1]())
    assert owner.started == 1, "在前台：到点照常续上"


def test_reset_forgets_the_cooldown_but_resume_does_not() -> None:
    """行集变了（resume）得等完冷却——loader 没换，对方的回绝还在有效期；换了 loader
    （reset：刷新 / 换目标）就翻篇：新首批都拿到了，真还限的话下一批会再报 429。"""
    owner = FakeOwner()
    host = FakeHost([10] * 5, content=8, view=34)
    engine = ScrollLoad(host, owner, group="test")
    engine._halted = True
    engine.rate_limited(30)

    engine.resume()
    assert not engine.halted and engine.cooling() > 0
    engine.manual()
    assert owner.started == 0, "换了行集也还在冷却里"

    engine._halted = True
    engine.reset()
    assert not engine.halted and engine.cooling() == 0
    assert owner.stopped == 1, "冷却定时器停掉：到点不会再触发"
    engine.manual()
    assert owner.started == 1, "新 loader 不带上一篇的冷却"
