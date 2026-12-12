"""未读管理三件套的主屏动线（stub 源，全离线）：边栏角标 / F4 只看未读 / Ctrl+Shift+R 清仓。"""

from __future__ import annotations

import asyncio
import re

import pytest
from textual.widgets import Label

from feedscope.core.registry import _REGISTRY
from feedscope.ui.app import FeedScopeApp
from feedscope.ui.dialogs import ConfirmScreen
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.screens.favorites import FavoritesScreen
from feedscope.ui.screens.main import MainScreen
from feedscope.ui.widgets import FeedNavItem
from tests.support.stubs import StubSource
from tests.support.tui import last_notification, main_list, row_marks, settle


@pytest.fixture()
def stub_registry():
    """只留 stub 源（同 test_read_state 的内联替换，见其注释）。"""
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    _REGISTRY[StubSource.source_id] = StubSource
    yield
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _badge(app: FeedScopeApp) -> str:
    """边栏第一个流项的完整文本（角标是 [dim]N[/dim] markup）。"""
    return str(app.main.query_one("#feed-nav-0", FeedNavItem).content)


def _badge_num(app: FeedScopeApp) -> int:
    """从角标 markup 里抽未读数（无角标 = 0）。"""
    m = re.search(r"\[dim\](\d+)\[/dim\]", _badge(app))
    return int(m.group(1)) if m else 0


def _rows(app: FeedScopeApp) -> list[str]:
    """主列表逐行圆点。"""
    return row_marks(main_list(app))


def test_sidebar_badge_decrements_live(stub_registry) -> None:
    """抓取后边栏带未读角标，Enter 读一条实时减一。"""
    asyncio.run(_run_badge())


async def _run_badge() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        assert await settle(pilot, lambda: _badge_num(app) == 3), _badge(app)
        await pilot.press("enter")
        assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("escape")
        assert await settle(pilot, lambda: isinstance(app.screen, MainScreen))
        assert await settle(pilot, lambda: _badge_num(app) == 2), "读完一条角标实时减一"


def test_unread_only_filter_and_recovery(stub_registry) -> None:
    """F4 只剩未读行；读过的行直接消失；关掉恢复全量。"""
    asyncio.run(_run_filter())


async def _run_filter() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        await pilot.press("ctrl+r")  # 第 0 条标已读（行内切换，不进详情）
        assert await settle(pilot, lambda: _rows(app)[0] == "")

        await pilot.press("f4")
        assert last_notification(app) == "只看未读：开"
        assert await settle(pilot, lambda: _rows(app) == ["●", "●"]), "只剩两条未读"
        assert app.sub_title.startswith("2 条")

        # 过滤态里 Enter 读完一条：行直接消失（newsboat 语义），角标同减。
        # 过滤后首行是 i1（video 类型，Enter 跳浏览器）：下移到 i2（topic）进详情
        await pilot.press("down")
        await pilot.press("enter")
        assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("escape")
        assert await settle(pilot, lambda: isinstance(app.screen, MainScreen))
        assert await settle(pilot, lambda: _rows(app) == ["●"]), "读过的行从过滤视图消失"
        assert await settle(pilot, lambda: _badge_num(app) == 1)

        await pilot.press("f4")
        assert last_notification(app) == "只看未读：关"
        assert await settle(pilot, lambda: len(_rows(app)) == 3), "关掉恢复全量"


def test_mark_all_read_with_confirm(stub_registry) -> None:
    """Ctrl+Shift+R 弹轻确认：确认后全量清空圆点、角标归零、过滤态清空。"""
    asyncio.run(_run_mark_all())


async def _run_mark_all() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        await pilot.press("ctrl+a")
        assert await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.click("#confirm-ok")
        assert await settle(pilot, lambda: isinstance(app.screen, MainScreen))
        assert await settle(pilot, lambda: _rows(app) == ["", "", ""]), "全量圆点清空"
        assert await settle(pilot, lambda: _badge_num(app) == 0)
        assert last_notification(app) == "已读 3 条"
        assert app.state.unread_count("stub", "one") == 0

        # 过滤态下的清仓：全空 + 专属空态指路
        await pilot.press("f4")
        assert await settle(pilot, lambda: app.main._shown() == [])
        await asyncio.sleep(0.3)  # 空转几拍：给迟到的重排 / 补货机会露头，空态不能被它们盖掉
        await pilot.pause()
        hint = app.main.query_one("#empty-hint", Label)
        assert hint.display and "F4" in str(hint.content)


def test_favorites_read_syncs_main_badge(stub_registry) -> None:
    """在收藏屏读一条：主屏同一行的圆点与边栏角标同步（跨屏路由）。"""
    asyncio.run(_run_cross_screen())


async def _run_cross_screen() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        assert await settle(pilot, lambda: _badge_num(app) == 3)
        await pilot.press("ctrl+f")
        await pilot.press("f3")
        assert await settle(pilot, lambda: isinstance(app.screen, FavoritesScreen))
        await pilot.press("enter")  # 在收藏屏里读它
        assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("escape")
        assert await settle(pilot, lambda: isinstance(app.screen, FavoritesScreen))
        await pilot.press("escape")
        assert await settle(pilot, lambda: isinstance(app.screen, MainScreen))
        assert await settle(pilot, lambda: _rows(app) == ["", "●", "●"]), "主屏行同步"
        assert await settle(pilot, lambda: _badge_num(app) == 2), "主屏角标同步"


def test_toggle_read_in_filter_removes_row(stub_registry) -> None:
    """过滤态下 Ctrl+R 标已读：行消失、角标递减、状态行计数同步（曾漏接
    _sync_after_read——单行点圆点在过滤态失配，行不动角标也不动）。"""
    asyncio.run(_run_toggle_in_filter())


async def _run_toggle_in_filter() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        await pilot.press("f4")
        assert await settle(pilot, lambda: _rows(app) == ["●", "●", "●"])
        assert await settle(pilot, lambda: _badge_num(app) == 3)

        await pilot.press("ctrl+r")  # 当前条目标已读
        assert await settle(pilot, lambda: _rows(app) == ["●", "●"]), "行从过滤视图消失"
        assert await settle(pilot, lambda: _badge_num(app) == 2), "角标递减"
        assert app.sub_title.startswith("2 条"), "状态行计数同步"


def test_load_more_updates_badge(paged_registry) -> None:
    """Ctrl+N 增量批：状态行与边栏角标都跟上（漏刷新边栏 = 停在旧值）。"""
    asyncio.run(_run_load_more_badge())


async def _run_load_more_badge() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 40)
        assert await settle(pilot, lambda: _badge_num(app) == 40)
        await pilot.press("ctrl+n")
        assert await settle(pilot, lambda: len(app.main.items) == 42)
        # 全新状态：首批 40 新 + 增量 2 新 = 本次会话累计 42 新（计数是累计的）
        assert app.sub_title == "42 条 · 42 新"
        assert await settle(pilot, lambda: _badge_num(app) == 42), "角标随增量批更新"


def test_back_to_back_sidebar_refreshes(stub_registry) -> None:
    """背靠背两次边栏刷新不得撞重复 id（sidebar worker 组曾无 exclusive：
    两个 _render_feed_sidebar 并发，A 挂完 B 再挂 → DuplicateIds 崩溃面板；
    测试里 settle 的等待天然串行，只有真机快操作才撞上——这里显式背靠背）。"""
    asyncio.run(_run_rapid_refresh())


async def _run_rapid_refresh() -> None:
    app = FeedScopeApp()
    async with app.run_test(size=(90, 36)) as pilot:
        assert await settle(pilot, lambda: len(app.main.items) == 3)
        app.main._refresh_sidebar()
        app.main._refresh_sidebar()  # 不等第一份完成再排第二份
        app.main._refresh_sidebar()
        assert await settle(pilot, lambda: _badge_num(app) == 3)
        ids = [w.id for w in app.main.query_one("#feed-nav").children if w.id]
        assert len(ids) == len(set(ids)), f"边栏出现重复 id：{ids}"


def test_navigation_rebuilds_never_interleave(stub_registry) -> None:
    """切流（高亮跟随的那次重建）与抓取收尾请求的那次重建背靠背到达，两侧导航各只
    挂一份。从前切站切流是直接 await 重建、抓取后走调度器：两条路一前一后交错挂载，
    旧项没摘净就挂新项 → DuplicateIds 崩溃面板（真机快操作可复现）。现在所有入口
    都只经调度器排程。"""

    async def flow() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 36)) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            main = app.main
            loop = asyncio.get_running_loop()
            # 调度器请求插在切流动作让出事件循环的那一刻：与它「同时」到达
            loop.call_soon(main._refresh_sidebar)
            loop.call_soon(main._refresh_tabs)
            await main.action_select_feed(1)
            assert await settle(pilot, lambda: main.flow.loader is not None)
            assert type(app.screen) is MainScreen, "没有崩溃面板"
            for container, ids in (("#feed-nav", ["feed-nav-0", "feed-nav-1"]), ("#source-tabs", ["source-tab-0"])):
                mounted = [w.id for w in main.query_one(container).children if w.id]
                assert mounted == ids, f"{container}：{mounted}"
            assert main.query_one("#feed-nav-1", FeedNavItem).has_class("feed-nav-active"), "高亮跟到最新"
            await main.action_select_feed(0)
            assert await settle(pilot, lambda: main.current_feed == "one" and main.flow.loader is not None)
            assert main.query_one("#feed-nav-0", FeedNavItem).has_class("feed-nav-active")

    asyncio.run(flow())


def test_footer_labels_are_translated(stub_registry) -> None:
    """zh 页脚两键是文案而非键名（retranslate 的既有纪律）。"""

    async def flow() -> None:
        app = FeedScopeApp()
        async with app.run_test(size=(90, 36)) as pilot:
            assert await settle(pilot, lambda: len(app.main.items) == 3)
            assert app.main._bindings.key_to_bindings["f4"][0].description == "只看未读"
            assert (
                app.main._bindings.key_to_bindings["ctrl+a"][0].description == "全部已读"
            )
            visible = {
                key for key, bs in app.main._bindings.key_to_bindings.items() if bs[0].show
            }
            assert visible == {"f1"}, "页脚只亮 F1（帮助入口自身必须可发现，其余全在 F1）"
            assert not app.main._bindings.key_to_bindings["ctrl+a"][0].show  # 隐藏键照常命中

            await pilot.press("enter")
            assert await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
            assert app.screen._bindings.key_to_bindings["right"][0].description == "下一篇"
            assert app.screen._bindings.key_to_bindings["left"][0].description == "上一篇"

    asyncio.run(flow())
