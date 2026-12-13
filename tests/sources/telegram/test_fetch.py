"""Telegram 取数层：单频道翻页的 before 游标（本页最小帖子号），与帖子号认不出时的收口。

不碰网络：fetch_channel_html 换成按游标回放的替身。页面用 fixtures.msg 拼
（data-post=「频道/编号」的最小消息容器）。
"""

from __future__ import annotations

import asyncio

import pytest

from feedscope.core.errors import SourceError
from feedscope.sources.telegram import fetch as tg_fetch
from feedscope.sources.telegram.fetch import TelegramFeedLoader
from tests.sources.telegram.fixtures import msg


def _text(body: str) -> str:
    return f'<div class="tgme_widget_message_text js-message_text" dir="auto">{body}</div>'


def _serve(monkeypatch: pytest.MonkeyPatch, pages: dict[str | None, str]) -> list[str | None]:
    """替身 fetch_channel_html：按 before 游标回放页面（None = 首页），记下每次要的游标。"""
    asked: list[str | None] = []

    async def fake(name: str, before: int | None = None) -> str:
        key = str(before) if before else None
        asked.append(key)
        return pages[key]

    monkeypatch.setattr(tg_fetch, "fetch_channel_html", fake)
    return asked


def _page(*posts: str) -> str:
    return "<html><body>" + "".join(msg(_text(f"消息 {p}"), f"alpha/{p}") for p in posts) + "</body></html>"


def test_cursor_is_the_smallest_post_number_of_the_batch(monkeypatch) -> None:
    """下一页的 before = 这一批里最小的帖子号；翻空即到头，到头后不再请求。"""
    asked = _serve(
        monkeypatch,
        {
            None: _page("13", "14", "15"),
            "13": _page("11", "12"),
            "11": "",
        },
    )
    loader = TelegramFeedLoader("alpha", "频道甲")
    # 每页倒排、全局最新在前（与「全部」流及其他源的时间线方向一致）
    assert [it.id for it in asyncio.run(loader.load_more())] == [
        "alpha/15",
        "alpha/14",
        "alpha/13",
    ]
    assert [it.id for it in asyncio.run(loader.load_more())] == ["alpha/12", "alpha/11"]
    assert asyncio.run(loader.load_more()) == [] and loader.done
    assert asyncio.run(loader.load_more()) == []
    assert asked == [None, "13", "11"], "到头后不再发请求"


def test_unreadable_post_numbers_surface_on_the_next_page(monkeypatch) -> None:
    """data-post 的形态变了、认不出帖子号：这一页照常上屏，再要翻页时报带改版指引的
    SourceError。修复前是裸抛 ValueError——首页解析出来了却整批失败，首屏只剩一句
    无名的技术异常，既不是内容也不是专门的空态指引。"""
    odd = "<html><body>" + msg(_text("甲"), "alpha#a") + msg(_text("乙"), "alpha#b") + "</body></html>"
    asked = _serve(monkeypatch, {None: odd})
    loader = TelegramFeedLoader("alpha", "频道甲")

    assert [it.title for it in asyncio.run(loader.load_more())] == ["乙", "甲"], "这一页照常上屏（倒排）"
    assert not loader.done and asked == [None], "游标认不出：没有再发请求"

    with pytest.raises(SourceError, match="改版") as caught:
        asyncio.run(loader.load_more())
    assert "@alpha" in str(caught.value), "说清是哪个频道"
    assert [it.title for it in loader.items] == ["乙", "甲"], "已上屏的内容不受影响"


def test_readable_posts_carry_the_cursor_when_some_are_not(monkeypatch) -> None:
    """个别帖子的编号认不出：认得出的那些照常给出游标，翻页不受影响。"""
    mixed = "<html><body>" + msg(_text("甲"), "alpha/9") + msg(_text("乙"), "alpha/x") + "</body></html>"
    asked = _serve(monkeypatch, {None: mixed, "9": _page("7")})
    loader = TelegramFeedLoader("alpha", "频道甲")
    assert len(asyncio.run(loader.load_more())) == 2
    assert [it.id for it in asyncio.run(loader.load_more())] == ["alpha/7"]
    assert asked == [None, "9"]
