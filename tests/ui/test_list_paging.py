"""主列表的翻页四键（Home / End / PgUp / PgDn）：都是移光标，全瞬时，只作用在列表上。

从前它们只滚视口：光标留在屏外，回车打开的是看不见的那条；Home / End 还是 1 秒动画。
夹具是分页桩：40 行、每行 2 行高，90×36 的终端里列表视口 33 行。
"""

from __future__ import annotations

import asyncio

import pytest

from feedscope.ui.app import FeedScopeApp
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.virtual_list import VirtualList
from tests.support.stubs import StubSourcePaged
from tests.support.tui import main_list, settle

SIZE = (90, 36)


@pytest.fixture()
def one_page_registry(paged_registry, monkeypatch):
    """分页桩再收窄成「一页到头」：翻页的算术不被补货追加的行搅乱。"""
    monkeypatch.setattr(StubSourcePaged, "PAGE_MORE", 0)


def _spy_scrolls(monkeypatch) -> list[tuple[str, object]]:
    """记下列表上的每一次滚动调用与它的 animate 实参（缺省没传记 None）。"""
    calls: list[tuple[str, object]] = []
    for name in (
        "scroll_to",
        "scroll_to_region",
        "scroll_home",
        "scroll_end",
        "scroll_page_up",
        "scroll_page_down",
    ):
        inner = getattr(VirtualList, name)

        def spy(self, *args, _name=name, _inner=inner, **kwargs):
            calls.append((_name, kwargs.get("animate")))
            return _inner(self, *args, **kwargs)

        monkeypatch.setattr(VirtualList, name, spy)
    return calls


def test_page_keys_move_the_cursor_through_the_list(one_page_registry, monkeypatch) -> None:
    """翻页 = 视口最后一行（留一行承接）顶到视口顶、光标落它上面；末页光标给末行；
    往回翻是逆操作。全程没有一次带动画的滚动。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 40)
            view = main_list(app)
            assert view.has_focus and (view.index, view.scroll_y) == (0, 0), "夹具：焦点在列表"
            assert view.scrollable_content_region.height == 33
            scrolls = _spy_scrolls(monkeypatch)

            await pilot.press("pagedown")
            assert (view.index, view.scroll_y) == (16, 32), "第 17 行顶到视口顶，光标在它上面"
            await pilot.press("pagedown")
            assert (view.index, view.scroll_y) == (32, 47), "倒数第二页已顶到底：光标在行 33"
            await pilot.press("pagedown")
            assert (view.index, view.scroll_y) == (39, 47), "末页：再往下没有了，光标给末行"
            await pilot.press("end")
            assert (view.index, view.scroll_y) == (39, 47)
            await pilot.press("pageup")
            assert (view.index, view.scroll_y) == (22, 14), "回到前一页，光标落它的末行"
            await pilot.press("pagedown")  # 再下一页：原路回来
            assert (view.index, view.scroll_y) == (23, 46)
            await pilot.press("pageup")
            await pilot.press("pageup")
            assert (view.index, view.scroll_y) == (6, 0), "首页：视口在顶，光标落它的末行"
            await pilot.press("home")
            assert (view.index, view.scroll_y) == (0, 0)

            assert scrolls, "夹具：确实滚了"
            assert {animate for _, animate in scrolls} <= {False, None}, (
                f"没有一次滚动带动画：{scrolls}"
            )

    asyncio.run(run())


def test_page_keys_follow_the_pane_focus(one_page_registry) -> None:
    """焦点在边栏时翻页键不去翻一个看不见的列表（键作用在焦点所在处）；回列表照常。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 40)
            view = main_list(app)
            await pilot.press("pagedown")
            assert view.index == 16
            await pilot.press("left")  # 进边栏
            assert view.has_class("pane-aside")
            for key in ("pagedown", "pageup", "end", "home"):
                await pilot.press(key)
            assert (view.index, view.scroll_y) == (16, 32), "列表不动"
            await pilot.press("down")  # 边栏里 ↓ 是切流
            assert await settle(pilot, lambda: app.main.current_feed == "two")
            await pilot.press("right")  # 回列表
            assert not view.has_class("pane-aside") and view.has_focus
            await pilot.press("end")
            assert view.index == len(view.rows) - 1

    asyncio.run(run())


def test_end_then_enter_opens_the_row_you_landed_on(one_page_registry) -> None:
    """End 把光标带到末行：回车打开的就是它（从前 End 只滚视口，回车开的是屏外的首行）。"""

    async def run() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=SIZE) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 40)
            await pilot.press("end")
            assert main_list(app).current is not None
            assert main_list(app).current.id == "i39"
            await pilot.press("enter")
            assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
            assert app.screen.item.id == "i39", "打开的是看得见的那条"
            await pilot.press("escape")
            assert await settle(pilot, lambda: app.screen is app.main)
            await pilot.press("home")
            await pilot.press("enter")
            assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
            assert app.screen.item.id == "i0"

    asyncio.run(run())
