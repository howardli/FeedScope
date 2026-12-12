"""列表行的数据与渲染件：一行是什么、怎么画。

- 行（Row）：一条 FeedItem 画成一行要用的全部纯数据——圆点 / 源名列 / 时间列 /
  元信息列 / 折行标题。行不是部件：列表控件（ui/virtual_list.py）只存行，行高在
  layout_row 里按折行算出来，列表再长也没有「挂几百个部件」的开销
- 画（row_strip）：一行的第几行 -> 一条定宽 Strip。文本直接进 Segment，不过 markup
  解析——用户与第三方文本在这条路上不可能被当成标记

度量与常量的对应关系在 ui/layout.py（只算不画），本模块只做数据与组装，不认识
任何控件：光标怎么走在 VirtualList 的动作里。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from rich.segment import Segment
from rich.style import Style
from textual.strip import Strip

from feedscope.core.models import FeedItem
from feedscope.core.source import Source
from feedscope.core.timefmt import fmt_relative
from feedscope.ui.layout import (
    MARK_COL_WIDTH,
    META_COL_SPARE,
    meta_col_text,
    title_col_width,
)
from feedscope.ui.wrap import wrap_display

# 行首圆点的二态字符（列宽与折行算术见 layout.MARK_COL_WIDTH）：● 未读
# （编辑器蓝，直到打开才消失——传统阅读器语义，刷新不动它）、空 = 已读。
# 「本批新抓到几条」是瞬态信息，归顶部状态行（main.status_with_new）
MARK_UNREAD = "●"

# 行文本进 Strip 前清掉的控制字符。Strip 是直接写给终端的原文：ESC 一类的字符
# 留着就是一个转义序列，换行会把一行拆成两行（标题里的换行另有去处，见 _wrap）
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0d\x1f\x7f-\x9f]")


@dataclass(slots=True)
class Columns:
    """一屏行的列宽（批内统一；内容自适应的算术在 ui/layout.py）。"""

    meta: int = 1 + META_COL_SPARE  # 元信息列
    tag: int = 0  # 源名列；0 = 不占列
    time: int = 0  # 相对时间列；0 = 不占列


@dataclass(slots=True)
class Row:
    """一行：条目 + 画它要用的文本，加上按当前列宽折好的版式（layout_row 填）。"""

    item: FeedItem
    unread: bool  # 圆点与标题置灰都看它；已读状态变了由列表改（VirtualList.mark_row）
    meta: str = ""  # 元信息列（类型标签 + 作者 / 热度，见 layout.meta_col_text）
    tag: str = ""  # 源名列（聚合流的订阅 / 频道名；跨源列表的源名）
    time: str = ""  # 相对时间（没有时间为空串；时间列出不出现由 Columns.time 定）
    title: list[str] = field(default_factory=list)
    byline: list[str] = field(default_factory=list)
    height: int = 1


class RowStyle(NamedTuple):
    """画一行要用的 Rich 样式；列表控件按光标态解析一次（VirtualList._row_style）。

    row 兼作未读标题的样式；已读标题用 read（置灰一级，圆点一列在浅色主题下不够
    醒目，靠它一眼分得出读过没读过）。"""

    row: Style
    mark: Style
    muted: Style  # 源名列 / 时间列
    meta: Style
    read: Style


def _plain(text: str) -> str:
    """进 Strip 的文本：制表符换成空格（Rich 的格宽算不了它），控制字符清掉。"""
    return _CONTROL_RE.sub("", text.replace("\t", " "))


def _wrap(text: str, width: int) -> list[str]:
    """按显示宽度折行；文本里的换行照旧分行（硬换行是数据的一部分）。"""
    return [line for para in text.split("\n") for line in wrap_display(para, width)]


def _line(lines: Sequence[str], index: int) -> str:
    return lines[index] if 0 <= index < len(lines) else ""


def _crop_cells(text: str, width: int) -> tuple[str, int]:
    """按格裁到不超 width（宽字符落不进余下的格就整格留白），返回 (文本, 格宽)。"""
    out: list[str] = []
    used = 0
    for ch in text:
        w = Segment(ch).cell_length
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out), used


def _cell(text: str, width: int, style: Style, *, right: bool = False) -> Segment:
    """定宽单元格：放得下就补空格到 width（right = 右对齐），放不下按格裁。

    宽度按 Rich 的口径量（Segment.cell_length）——Strip 的总宽必须是整数格，
    这里的补空格、裁剪都以终端实际收到的那一格为准。"""
    length = Segment(text).cell_length
    if length > width:
        text, length = _crop_cells(text, width)
    pad = " " * (width - length)
    return Segment(pad + text if right else text + pad, style)


def make_rows(
    items: Sequence[FeedItem],
    source_of: Callable[[FeedItem], Source],
    *,
    unread: Callable[[FeedItem], bool],
    tag: Callable[[FeedItem], str] | None = None,
) -> list[Row]:
    """条目批 -> 行数据批。source_of 按条目取源（跨源列表里相邻两行可能来自不同
    源）；unread 给未读态；tag 缺省取条目自带的源名（聚合流的订阅 / 频道名），
    收藏屏 / 搜索屏换成 cross_source_tag。"""
    return [
        Row(
            it,
            unread(it),
            meta=_plain(meta_col_text(source_of(it), it)),
            tag=_plain(it.tag if tag is None else tag(it)),
            time=fmt_relative(it.published),
        )
        for it in items
    ]


def layout_row(row: Row, columns: Columns, width: int) -> int:
    """按列宽与内容区宽折好一行，返回它占几行（标题与元信息取行数多的那个：元信息
    列里折行的长署名会让行比标题高）。width = 列表内容区的宽。

    行高只有这一处算术：列表里的行走它，没上屏的行也走它（VirtualList.measure
    估首屏攒批的高度）——两边折出来逐行一致，攒批判「够不够一屏」才判得准。"""
    row.title = _wrap(
        row.item.title, title_col_width(width, columns.meta, columns.tag, columns.time)
    )
    row.byline = _wrap(row.meta, columns.meta)
    row.height = max(len(row.title), len(row.byline))
    return row.height


def row_strip(row: Row, line: int, width: int, columns: Columns, style: RowStyle) -> Strip:
    """一行的第 line 行（0 起）画成一条恰好 width 格宽的 Strip。

    版式：留白 | 圆点 2 | [源名] | [时间] | 元信息 | 间隙 | 标题（占满余下）| 留白。
    圆点 / 源名 / 时间只画在首行，续行留空格——光标行的底色要铺满整行。终端窄到
    列都摆不下时右边被裁（title_col_width 有下限，见 ui/layout.py）。"""
    top = line == 0
    base = style.row
    title_style = base if row.unread else style.read
    segments = [
        Segment(" ", base),
        _cell(
            MARK_UNREAD if top and row.unread else "",
            MARK_COL_WIDTH,
            style.mark if row.unread else base,
        ),
    ]
    if columns.tag:
        segments.append(_cell(row.tag if top else "", columns.tag, style.muted))
    if columns.time:
        segments.append(
            _cell(row.time if top else "", columns.time, style.muted, right=True)
        )
    segments.extend(
        [
            _cell(_line(row.byline, line), columns.meta, style.meta, right=True),
            Segment(" ", base),
            _cell(
                _line(row.title, line),
                title_col_width(width, columns.meta, columns.tag, columns.time),
                title_style,
            ),
            Segment(" ", base),
        ]
    )
    strip = Strip(segments)
    return strip if strip.cell_length == width else strip.crop(0, width)
