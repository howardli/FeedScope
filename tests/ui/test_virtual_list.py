"""虚拟列表本体（ui/virtual_list.py）：行是数据、只画视口里那几行。

Textual 的 ListView 不虚拟化，一行曾是六个部件：几百行挂上去要一秒多。这里钉住
替代它的自绘控件的四件事——版式（每条 Strip 恰好内容区宽、各列跨行对齐、内容以下
留白）、光标键（Home / End / 翻页都是移光标，全瞬时，翻页之间不断行）、改宽（顶上
那一行留在顶上）与开销（追加只折新行、标记只重画那一行——都不随行数增长）。

只装一个列表的最小壳（ListApp）驱动：量几何、画行要真布局，但不起整套 TUI。
"""

from __future__ import annotations

import asyncio
import time

from rich.segment import Segment
from rich.style import Style
from textual.app import App, ComposeResult
from textual.geometry import Region, Size
from textual.strip import Strip

from feedscope.core.models import FeedItem
from feedscope.core.source import UNKNOWN_SOURCE
from feedscope.ui import virtual_list as vl
from feedscope.ui.layout import MARK_COL_WIDTH, title_col_width
from feedscope.ui.list_render import Columns, Row, RowStyle, make_rows
from feedscope.ui.virtual_list import PAGE_OVERLAP, VirtualList
from feedscope.ui.wrap import wrap_display


class ListApp(App[None]):
    """只装一个虚拟列表的最小壳；列表发上来的 Highlighted / Selected 记在 events。"""

    def __init__(self, rows: list[Row] | None = None, columns: Columns | None = None) -> None:
        super().__init__()
        self._rows = rows or []
        self._columns = columns
        self.events: list[tuple[str, int | None]] = []

    def compose(self) -> ComposeResult:
        yield VirtualList(id="list")

    def on_mount(self) -> None:
        self.query_one(VirtualList).set_rows(self._rows, index=0, columns=self._columns)

    def on_virtual_list_highlighted(self, event: VirtualList.Highlighted) -> None:
        self.events.append(("highlighted", event.index))

    def on_virtual_list_selected(self, event: VirtualList.Selected) -> None:
        self.events.append(("selected", event.index))


def _row(
    i: int,
    title: str,
    *,
    unread: bool = True,
    meta: str = "",
    tag: str = "",
    published: float | None = None,
) -> Row:
    item = FeedItem(
        source="s", id=f"i{i}", title=title, url="https://e.com", meta=meta, published=published
    )
    rows = make_rows(
        [item], lambda _it: UNKNOWN_SOURCE, unread=lambda _it: unread, tag=lambda _it: tag
    )
    return rows[0]


def _tall(n: int, start: int = 0) -> list[Row]:
    """n 行、每行两行高的行集：标题里带硬换行——行高不随宽度变，页边界算得准。"""
    return [_row(start + i, f"{start + i} 上\n{start + i} 下") for i in range(n)]


def _long(n: int, start: int = 0) -> list[Row]:
    """n 行长标题（任何常规宽度都折好几行）。"""
    return [_row(start + i, f"第 {start + i} 条：" + "很长的标题，" * 30) for i in range(n)]


def _painted(view: VirtualList, y: int) -> Strip:
    """列表第 y 行画出来的 Strip（经框架的样式管线，与送到终端的一致）。"""
    return view.render_lines(Region(0, y, view.size.width, 1))[0]


def _first_style(line: Strip) -> Style:
    """Strip 首格的样式（整行同底时看它）。"""
    return next(iter(line)).style


def _segment(line: Strip, needle: str):
    return next(seg for seg in line if needle in seg.text)


def _cell_x(line: str, needle: str) -> int:
    """needle 首字符落在第几格（CJK 一字两格，字符下标不等于格）。"""
    return Segment(line[: line.index(needle)]).cell_length


def _cell_span(line: str, start: int, end: int) -> str:
    """按格取子串。"""
    out: list[str] = []
    x = 0
    for ch in line:
        w = Segment(ch).cell_length
        if x >= start and x + w <= end:
            out.append(ch)
        x += w
        if x >= end:
            break
    return "".join(out)


NO_STYLE = RowStyle(Style(), Style(), Style(), Style(), Style())  # 只看文本，不看样式
ACTIONS = ("cursor_up", "cursor_down", "cursor_home", "cursor_end", "cursor_page_up", "cursor_page_down")


def _text(view: VirtualList, index: int) -> str:
    """第 index 行首行的纯文本（不带样式）。"""
    return vl.row_strip(view.rows[index], 0, 200, view.columns, NO_STYLE).text


# ---- 版式 ----


def test_rows_lay_out_at_the_content_width() -> None:
    """长标题按标题列宽折行、行高 = 折出来的行数、内容高 = 各行之和；视口外的行画出来是空白。"""

    async def run() -> None:
        long_title = "很长的标题，用来折行的。" * 12
        rows = [_row(0, "短"), _row(1, long_title), _row(2, "再一个短的")]
        app = ListApp(rows)
        async with app.run_test(size=(40, 12)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            width = view.scrollable_content_region.width
            columns = view.columns
            title_w = title_col_width(width, columns.meta, columns.tag, columns.time)
            heights = [1, len(wrap_display(long_title, title_w)), 1]
            assert heights[1] > 2, "夹具：长标题确实折了不止一行"
            assert [row.height for row in view.rows] == heights
            assert view.content_height == sum(heights), "内容高 = 各行行高之和"
            assert view.virtual_size == Size(width, sum(heights)), "滚动条量的是内容高"
            assert [view.row_at(line) for line in range(sum(heights) + 1)] == [
                0,
                *([1] * heights[1]),
                2,
                None,
            ], "内容区第几行落在哪一行上；超出内容为 None"
            assert view.top_row == 0

            lines = [_painted(view, y) for y in range(view.size.height)]
            assert {line.cell_length for line in lines} == {width}, "每条 Strip 恰好内容区宽"
            text = [line.text.rstrip() for line in lines]
            assert text[0].endswith("短") and long_title[:8] in text[1], "画的是行自己的文本"
            assert not any(text[sum(heights) :]), "内容以下留白，不串行"

    asyncio.run(run())


def test_columns_line_up_across_rows() -> None:
    """圆点占两格；源名列 / 时间列 / 元信息列跨行对齐，标题列起头一致；已读行的圆点位是空白；
    摆不下的源名 / 元信息按格裁（宽字符落不进余下的格就整格留白），后面的列不串位。"""

    async def run() -> None:
        now = time.time()
        rows = [
            _row(0, "甲", tag="甲报", published=now - 3600, meta="1 赞"),
            _row(1, "乙", tag="乙刊日报", published=now - 13 * 86400, meta="12345 赞"),
            _row(2, "丙", tag="甲报", unread=False, meta="作者"),
            _row(3, "丁", tag="放不下的很长订阅名", meta="123456789 赞"),
        ]
        app = ListApp(rows, Columns(meta=10, tag=9, time=6))
        async with app.run_test(size=(60, 6)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            lines = [_text(view, i) for i in range(4)]
            assert [line[:3] for line in lines] == [" ● ", " ● ", "   ", " ● "], "圆点占两格；已读留空"
            tags = {_cell_x(line, row.tag[:4]) for line, row in zip(lines, rows, strict=True)}
            assert len(tags) == 1, "源名列成列"
            edges = {_cell_x(line, r.time) + Segment(r.time).cell_length for line, r in zip(lines[:2], rows[:2], strict=True)}
            assert len(edges) == 1, "时间右对齐成列"
            assert lines[3][:8] == " ● 放不下的 ", "摆不下的源名按格裁到列宽（9 格）"
            assert _cell_span(lines[3], 12, 18) == " " * 6, "无时间的行：时间列空占位"
            assert _cell_span(lines[3], 18, 28) == "123456789 ", "超长元信息按格裁到列宽"
            title_x = 1 + MARK_COL_WIDTH + view.columns.tag + view.columns.time + view.columns.meta + 1
            assert [_cell_span(line, title_x, 200).rstrip() for line in lines] == [
                "甲",
                "乙",
                "丙",
                "丁",
            ], "标题列起头一致"
            assert [_cell_span(line, title_x - 1, title_x) for line in lines] == [" "] * 4, (
                "标题前留一格间隙"
            )

    asyncio.run(run())


def test_narrow_terminal_crops_instead_of_overflowing() -> None:
    """终端窄到列都摆不下：右边被裁，每条 Strip 仍恰好内容区宽（不出横向滚动）。"""

    async def run() -> None:
        rows = [_row(0, "窄终端里肯定放不下的长标题" * 6, meta="12345 赞", tag="订阅名")]
        app = ListApp(rows, Columns(meta=8, tag=7))
        async with app.run_test(size=(18, 4)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            width = view.scrollable_content_region.width
            assert width < 18, "夹具：滚动条占着位"
            for y in range(view.size.height):
                assert view.render_line(y).cell_length == width, "裁到内容区宽（滚动条那两格归它自己画）"
                assert _painted(view, y).cell_length == view.size.width, "上屏的 Strip 由框架补到控件宽"
            lines = [_painted(view, y) for y in range(view.size.height)]
            assert "●" in lines[0].text and "订阅名" in lines[0].text, "裁的是右边：行首的圆点、源名列还在"

    asyncio.run(run())


# ---- 光标键：移光标、全瞬时、翻页不断行 ----


def test_home_end_and_paging_move_the_cursor_without_animation() -> None:
    """Home / End / 翻页都是移光标。翻页 = 视口最后一行（留 PAGE_OVERLAP 行承接）之后的
    第一行顶到视口顶、光标落在它上面——这一页的末行就是下一页的首行，连着翻不断片；
    往回翻是镜面。全是同步生效：调用返回时滚动位置已经到位，没有动画。"""
    assert PAGE_OVERLAP == 1

    async def run() -> None:
        app = ListApp(_tall(30))
        async with app.run_test(size=(40, 11)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert view.scrollable_content_region.height == 11, "夹具：视口 11 行"
            assert all(row.height == 2 for row in view.rows), "夹具：每行两行高"
            assert (view.index, view.scroll_y) == (0, 0)

            pages = [(5, 10), (10, 20), (15, 30), (20, 40), (25, 49), (29, 49)]
            for index, y in pages:  # 末页：再往下没有了，光标给末行（49 = 最大滚动位置）
                view.action_cursor_page_down()
                assert (view.index, view.scroll_y) == (index, y), "调用返回时已到位"
            assert view.scroll_y == view.max_scroll_y
            view.action_cursor_page_down()  # 到底再翻：原地不动
            assert (view.index, view.scroll_y) == (29, 49)

            # 往回翻是下一页的逆：回到原来那一页（页顶还是那行），光标落在它的末行
            view.action_cursor_page_up()
            assert (view.index, view.scroll_y) == (23, 38), "末页的上一页：行 19..23"
            view.action_cursor_page_up()
            assert (view.index, view.scroll_y) == (18, 28)
            view.action_cursor_page_down()  # 再下一页：原路回来
            assert (view.index, view.scroll_y) == (19, 38)
            view.action_cursor_page_up()
            assert (view.index, view.scroll_y) == (18, 28)

            view.action_cursor_home()
            assert (view.index, view.scroll_y) == (0, 0)
            view.action_cursor_page_up()  # 顶上再翻：光标给首行
            assert (view.index, view.scroll_y) == (0, 0)
            view.action_cursor_page_down()
            view.action_cursor_page_up()  # 首页的下一页再回来
            assert (view.index, view.scroll_y) == (4, 0)
            view.action_cursor_end()
            assert (view.index, view.scroll_y) == (29, 49), "End：光标与视口都在末尾"

            view.action_cursor_down()
            assert view.index == 29, "↓ 到头停在末行"
            view.action_cursor_up()
            view.action_cursor_up()  # 光标往上走：视口只在光标要出界时才动
            assert view.index == 27 and view.scroll_y == view.max_scroll_y

    asyncio.run(run())


def test_width_change_keeps_the_top_row() -> None:
    """改宽后全部重折（行高变了）：原先顶上那一行还顶在视口顶上——同一个滚动位置对着的
    不能换成别的行。只改高不重折。"""

    async def run() -> None:
        app = ListApp(_long(30))
        async with app.run_test(size=(40, 11)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert all(row.height >= 4 for row in view.rows), "夹具：窄终端里每行好几行"
            view.action_cursor_page_down()
            view.action_cursor_page_down()
            top = view.top_row
            assert top == 2 and view.scroll_y == view.rows[0].height * 2, "夹具：滚到第 3 行的行首"
            narrow = [row.height for row in view.rows]

            await pilot.resize_terminal(200, 11)  # 宽到标题折不了几行
            await pilot.pause()
            assert view.rows[0].height < narrow[0], "夹具：改宽后行变矮了"
            assert view.top_row == top, "顶上那一行留在顶上"
            assert view.scroll_y == sum(row.height for row in view.rows[:top]), "而且顶齐"

            await pilot.resize_terminal(30, 11)  # 再改窄
            await pilot.pause()
            assert view.top_row == top
            assert view.scroll_y == sum(row.height for row in view.rows[:top])

            heights = [row.height for row in view.rows]
            await pilot.resize_terminal(30, 5)  # 只改高：行高不变
            await pilot.pause()
            assert view.top_row == top
            assert [row.height for row in view.rows] == heights, "宽度没变：不重折"

    asyncio.run(run())


def test_highlighted_and_selected_messages() -> None:
    """光标动了发 Highlighted（index 是发消息那一刻的）、Enter 发 Selected；换行集只报一次。"""

    async def run() -> None:
        app = ListApp(_tall(4))
        async with app.run_test(size=(40, 10)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert app.events == [("highlighted", 0)], "换行集只报一次光标变化，挂载不空报"
            view.action_cursor_down()
            view.action_cursor_down()
            view.index = 2  # 光标没动：不报
            await pilot.pause()
            assert app.events == [("highlighted", 0), ("highlighted", 1), ("highlighted", 2)]
            view.action_select_cursor()
            await pilot.pause()
            assert app.events[-1] == ("selected", 2)
            assert view.current is view.rows[2].item

            view.set_rows(_tall(3, start=10), index=9)  # 光标夹到行集末尾
            await pilot.pause()
            assert view.index == 2 and view.current is view.rows[2].item
            assert app.events[-1] == ("highlighted", 2), "换行集只报一次，且报的是新值"

            view.clear()
            assert view.index is None and view.current is None and view.content_height == 0
            view.action_select_cursor()
            await pilot.pause()
            assert app.events[-1] == ("highlighted", None), "空表：Enter 不发 Selected"

    asyncio.run(run())


def test_empty_list_is_a_blank_surface() -> None:
    """空表：画出来是整片底色，翻页 / Home / End 不报错、不滚。"""

    async def run() -> None:
        app = ListApp([])
        async with app.run_test(size=(30, 6)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            for y in range(view.size.height):
                assert not _painted(view, y).text.strip()
            for action in ACTIONS:
                getattr(view, f"action_{action}")()
            assert (view.index, view.scroll_y, view.content_height) == (None, 0, 0)

    asyncio.run(run())


def test_mouse_click_opens_the_clicked_row() -> None:
    """鼠标：点一行 = 光标过去 + 打开（与 ListView 同一条动线）；悬停行换底色。"""

    async def run() -> None:
        app = ListApp(_tall(4))  # 8 行高，视口 11 行：底下有空白
        async with app.run_test(size=(40, 11)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            await pilot.click(VirtualList, offset=(4, 5))  # 内容区第 5 行 = 第 2 行的第二行
            assert view.index == 2 and view.has_focus, "光标过去，列表拿到焦点"
            assert app.events[-1] == ("selected", 2)
            await pilot.click(VirtualList, offset=(4, 10))  # 点在内容以下
            assert view.index == 2 and app.events[-1] == ("selected", 2), "空白处不算点中行"

            hover_bg = view.get_component_rich_style("vlist--hover").bgcolor
            row_bg = view.get_component_rich_style("vlist--row").bgcolor
            assert hover_bg != row_bg, "夹具：主题给了悬停底色"
            await pilot.hover(VirtualList, offset=(4, 7))  # 悬停第 3 行（占第 6、7 行）
            await pilot.pause()
            assert _first_style(_painted(view, 6)).bgcolor == hover_bg
            assert _first_style(_painted(view, 0)).bgcolor != hover_bg, "别的行不变"
            await pilot.hover(VirtualList, offset=(4, 10))  # 移到内容以外
            await pilot.pause()
            assert _first_style(_painted(view, 6)).bgcolor == row_bg, "悬停底色撤掉"

    asyncio.run(run())


def test_hover_follows_the_mouse_when_content_moves_under_it() -> None:
    """鼠标没动而列表在它底下滚动（滚轮 / 键盘）：悬停换成此刻压在鼠标底下的那一行。
    修复前亮着的一直是下标没变的那一行——它已经滚开，鼠标底下那行反而不亮，直到
    鼠标再动一下。"""

    async def run() -> None:
        app = ListApp(_tall(12))  # 12 行 × 2 行高 = 24 行内容，视口 11 行
        async with app.run_test(size=(40, 11)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            hover_bg = view.get_component_rich_style("vlist--hover").bgcolor
            row_bg = view.get_component_rich_style("vlist--row").bgcolor
            await pilot.hover(VirtualList, offset=(4, 7))  # 内容区第 7 行 = 第 3 行的第二行
            await pilot.pause()
            assert view._hover == 3

            view.scroll_to(y=2, animate=False, immediate=True)  # 内容上走两行
            await pilot.pause()
            assert view._hover == 4, "鼠标底下换成了第 4 行"
            assert _first_style(_painted(view, 6)).bgcolor == hover_bg, "第 4 行（屏上第 6、7 行）亮"
            assert _first_style(_painted(view, 4)).bgcolor == row_bg, "滚开的第 3 行不再亮"

            # 行集换成每行一行高的：set_rows 把视口带回光标行（顶部），鼠标停在内容区
            # 第 7 行，压着的换成第 7 行——不再是一行两行高时的第 3 行
            view.set_rows([_row(i, f"单行 {i}") for i in range(20)], index=0)
            await pilot.pause()
            assert view.scroll_offset.y == 0 and view._hover == 7, "行集换了：按新行高重算"

    asyncio.run(run())


# ---- 开销：不随行数增长 ----


def test_appending_only_wraps_the_new_rows(monkeypatch) -> None:
    """追加一批只折新进来的行；标记一行只重画那一行——五千行的列表和五行一样快。"""
    wrapped: list[int] = []
    inner = vl.layout_row

    def spy(row: Row, columns: Columns, width: int) -> int:
        wrapped.append(id(row))
        return inner(row, columns, width)

    repaints: list[tuple[int, int]] = []
    inner_refresh = VirtualList.refresh_lines

    def spy_refresh(self: VirtualList, line_y: int = 0, height: int | None = None) -> None:
        repaints.append((line_y, height or 0))
        inner_refresh(self, line_y, height)

    monkeypatch.setattr(vl, "layout_row", spy)
    monkeypatch.setattr(VirtualList, "refresh_lines", spy_refresh)

    async def run() -> None:
        app = ListApp(_long(5000))
        async with app.run_test(size=(60, 10)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert len(view.rows) == 5000

            new = _long(100, start=5000)
            wrapped.clear()
            repaints.clear()
            view.add_rows(new)
            assert sorted(wrapped) == sorted(map(id, new)), "只折了新进来的 100 行"
            assert len(view.rows) == 5100 and view.top_row == 0, "视口没动"
            assert len(repaints) <= 2, f"只重画新行那一段（多出的一下是滚动条出没），实际 {repaints}"

            wrapped.clear()
            view.set_rows(view.rows, index=view.index)  # 整表换（刷新 / 过滤重排）才全折
            assert len(wrapped) == 5100, "整表换：每行折一次，一遍到位"

            repaints.clear()
            view.mark_row(4999, unread=False)
            top = sum(row.height for row in view.rows[:4999])
            assert repaints == [(top, view.rows[4999].height)], "只重画这一行"

    asyncio.run(run())


def test_measure_matches_what_the_rows_take_once_listed() -> None:
    """measure（还没上屏先折一遍，首屏攒批判够不够一屏用）：滚动条在时与这些行真进了
    列表之后一样高；滚动条不在时按「它会出来」的窄两格估——只会偏多，不会让首屏铺不满。"""

    async def run() -> None:
        app = ListApp(_long(30))
        async with app.run_test(size=(50, 10)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert view.show_vertical_scrollbar, "夹具：长列表，滚动条在"
            assert view.measure(_long(30)) == view.content_height, "估的高 = 上的高"
            before = view.content_height
            more = _long(20, start=30)
            measured = view.measure(more)
            view.add_rows(more)
            assert measured == view.content_height - before == sum(r.height for r in more), (
                "追加进来的高 = 估的高（滚动条前后都在，宽度没变）"
            )

        # 滚动条不在（内容不满一屏）：标题正好占满整行宽——按窄两格估就折成两行
        app = ListApp([_row(0, "占位")])
        async with app.run_test(size=(50, 10)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert not view.show_vertical_scrollbar
            full = view.scrollable_content_region.width
            title_w = title_col_width(full, view.columns.meta, view.columns.tag, view.columns.time)
            title = "标" * (title_w // 2)  # 正好占满标题列（一字两格）
            edge = [_row(i, title) for i in (1, 2)]
            assert view.measure(edge) == 4, "按滚动条占着位估：各折成两行"
            view.add_rows(edge)
            assert view.content_height == 3, "真进来时滚动条没出来：各一行"

    asyncio.run(run())


# ---- 行的已读态与样式 ----


def test_mark_item_finds_the_row_by_identity() -> None:
    """mark_item 按 (source, id) 找行——别的屏回写时传来的可能是快照副本；找不到 / 越界不报错。"""

    async def run() -> None:
        rows = [_row(0, "a"), _row(1, "b"), _row(2, "c")]
        app = ListApp(rows)
        async with app.run_test(size=(40, 6)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            view.mark_item(FeedItem(source="s", id="i1", title="副本", url="u"), unread=False)
            assert [row.unread for row in view.rows] == [True, False, True]
            view.mark_item(FeedItem(source="other", id="i0", title="别的源", url="u"), unread=False)
            view.mark_item(FeedItem(source="s", id="nope", title="不在列表里", url="u"), unread=False)
            for index in (-1, 3, 10**6):
                view.mark_row(index, unread=False)
            assert [row.unread for row in view.rows] == [True, False, True], "找不到就什么都不做"
            assert [_text(view, i)[:3] for i in range(3)] == [" ● ", "   ", " ● "], "圆点跟着态走"
            view.mark_row(1, unread=True)
            assert _text(view, 1)[:3] == " ● "

    asyncio.run(run())


def test_row_styles_follow_the_cursor_and_the_focus() -> None:
    """画出来的样式跟 COMPONENT_CLASSES 走（主题可改）：光标行是 vlist--cursor 的底与字色，
    普通行是 vlist--row，已读标题走 vlist--read，圆点走 vlist--mark；列表挂着 pane-aside
    （主屏焦点在边栏 / 源栏）时光标行不亮、圆点回到 primary；失焦时是暗光标。"""

    async def run() -> None:
        rows = [_row(0, "零"), _row(1, "壹"), _row(2, "贰")]
        app = ListApp(rows)
        async with app.run_test(size=(40, 6)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)
            assert view.has_focus

            def rich(name: str) -> Style:
                return view.get_component_rich_style(f"vlist--{name}")

            cursor, plain = rich("cursor"), rich("row")
            assert cursor.bgcolor != plain.bgcolor, "夹具：光标行有底色"
            line0, line1 = _painted(view, 0), _painted(view, 1)
            assert _first_style(line0).bgcolor == cursor.bgcolor
            assert _segment(line0, "零").style.color == cursor.color
            assert _segment(line0, "●").style.color == cursor.color, "光标行的圆点 = 行文字色"
            assert _first_style(line1).bgcolor == plain.bgcolor
            assert _segment(line1, "壹").style.color == plain.color, "未读标题是正文色"
            assert _segment(line1, "●").style.color == rich("mark").color
            view.mark_row(1, unread=False)
            assert _segment(_painted(view, 1), "壹").style.color == rich("read").color, "已读置灰"

            view.add_class("pane-aside")
            await pilot.pause()
            assert view.has_focus, "夹具：焦点没动，只是主屏焦点在别处"
            assert _first_style(_painted(view, 0)).bgcolor == plain.bgcolor, "光标行不亮"
            assert _segment(_painted(view, 0), "●").style.color == rich("mark").color, "圆点回到蓝"

            view.remove_class("pane-aside")
            app.set_focus(None)
            await pilot.pause()
            assert not view.has_focus
            assert rich("cursor").bgcolor != cursor.bgcolor, "夹具：暗光标与亮光标不同色"
            assert _first_style(_painted(view, 0)).bgcolor == rich("cursor").bgcolor, "失焦：暗光标"

    asyncio.run(run())


# ---- 未读导航（本体从 list_render 搬进列表，主屏与本地列表屏共用）----

READ_IDS = {"i0", "i1", "i4"}  # 已读的条目；i3 是会跳浏览器（不可读）的类型


def _is_read(it: FeedItem) -> bool:
    return it.id in READ_IDS


def _readable(it: FeedItem) -> bool:
    return it.id != "i3"


def test_unread_navigation_wraps_and_stops_at_the_edges() -> None:
    """]/ [ 环扫一圈找未读；←→ 换篇沿方向走到下一条可读的，到边不动只返回 None。"""

    async def run() -> None:
        rows = [_row(i, str(i)) for i in range(6)]
        app = ListApp(rows)
        async with app.run_test(size=(40, 8)) as pilot:
            await pilot.pause()
            view = app.query_one(VirtualList)

            view.index = 1
            assert view.jump_unread(_is_read, +1) and view.index == 2
            view.index = 5
            assert view.jump_unread(_is_read, +1) and view.index == 2, "环扫：绕回去"
            assert view.jump_unread(_is_read, -1) and view.index == 5, "反方向同理"
            view.index = 3
            assert not view.jump_unread(lambda _it: True, +1), "一圈无未读"
            assert view.index == 3, "不动光标"

            step = view.step_to
            view.index = 0
            assert step(+1, readable=_readable, is_read=_is_read).id == "i1"
            view.index = 0
            assert step(+1, readable=_readable, is_read=_is_read, unread_only=True).id == "i2"
            assert step(+1, readable=_readable, is_read=_is_read, unread_only=True).id == "i5", (
                "跳过不可读的 i3、已读的 i4"
            )
            assert step(+1, readable=_readable, is_read=_is_read) is None, "到边"
            assert view.index == 5, "不动光标"
            assert step(-1, readable=_readable, is_read=_is_read).id == "i4"
            assert step(-1, readable=_readable, is_read=_is_read, unread_only=True).id == "i2"
            view.clear()
            assert not view.jump_unread(_is_read, +1) and view.index is None
            assert step(+1, readable=_readable, is_read=_is_read) is None, "空表"

    asyncio.run(run())
