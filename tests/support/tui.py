"""Textual Pilot 的轮询等待与通知读取（worker / 事件循环需要喘息）。"""

from __future__ import annotations

import asyncio

from rich.style import Style
from textual.pilot import Pilot
from textual.widgets import Input

from feedscope.ui.list_render import MARK_UNREAD, RowStyle, row_strip
from feedscope.ui.widgets import FeedListView

_NO_STYLE = RowStyle(Style(), Style(), Style(), Style(), Style())  # 只看文本，不看样式


def main_list(app) -> FeedListView:
    """主屏的条目列表。

    行是数据不是部件（ui/virtual_list.py）：条目看 rows[i].item，列文本看 rows[i] 的
    meta / tag / time，圆点用 row_marks——断言不伸手进控件内部。"""
    return app.main.query_one("#feed", FeedListView)


def row_marks(view) -> list[str]:
    """列表逐行的圆点（"●" 未读 / "" 已读），按画出来会是什么给。"""
    return [MARK_UNREAD if row.unread else "" for row in view.rows]


def row_line(view, index: int) -> str:
    """第 index 行首行画出来的文本（不带样式）：列成不成列、哪一列放了什么，看它。"""
    return row_strip(view.rows[index], 0, 200, view.columns, _NO_STYLE).text


async def settle(pilot: Pilot, cond, timeout: float = 5.0) -> bool:
    """轮询等条件成立：worker / 事件循环需要喘息。默认 5s——CI 慢机的冷启动
    常超 3s（历史上 test_account 因此闪断），只在失败路径上多等，不拖慢通过路径。"""
    for _ in range(int(timeout / 0.05)):
        await asyncio.sleep(0.05)
        await pilot.pause()
        if cond():
            return True
    return cond()


async def filter_by(pilot: Pilot, text: str) -> None:
    """/ 标题过滤：弹输入层，填词回车（走 Input 的 enter 绑定，值即 Submitted 的值）。

    CJK 词没法经 Pilot 直注按键（press 吃键名不吃文本），值直接写进 Input.value。"""
    await pilot.press("/")
    await settle(pilot, lambda: pilot.app.screen.query("#input-line"))
    pilot.app.screen.query_one("#input-line", Input).value = text
    await pilot.press("enter")


def last_notification(app) -> str:
    """最近一条 notify 的正文（Textual 的通知面板在 _notifications）。"""
    notes = list(getattr(app, "_notifications", []))
    return str(notes[-1].message) if notes else ""
