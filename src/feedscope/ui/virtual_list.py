"""虚拟列表：只画视口里那几行的条目列表，开销不随行数增长。

Textual 的 ListView 不虚拟化：一行是六个部件，几百行挂上去就要一秒多，主列表
边滚边补货只会越长（实测 400 行重排 1.6 秒）。这里是 Line API 的自绘控件（与框架
自己的 OptionList 同一做法）：行是数据（list_render.Row），行高按折行算出来而不
挂载——滚动只是换一行号，追加只折新进来的行，改宽是整表重折一次（每行十几微秒）。

- 行与光标：set_rows / add_rows 换行集；index 是光标行（与 ListView 同名同义），
  变了发 Highlighted，Enter / 鼠标点击发 Selected。行高即知即得（content_height），
  滚动加载引擎不必等布局
- 键位全瞬时：↑↓ 移光标；Home / End / PgUp / PgDn 也是移光标——一页走完光标落在
  新一页的头（尾）一行上，连着翻不跳行。Textual 的默认翻页只滚视口：光标留在
  屏外，回车打开的是看不见的那条
- 版式：列宽由宿主给（set_columns，内容自适应的算术在 ui/layout.py）；视口宽度
  变了（改终端宽、滚动条出没）行自己重折，顶上那一行留在顶上
- 样式走 COMPONENT_CLASSES（主题可改）：vlist--cursor 是光标行，列表没焦点时是
  暗光标；pane-aside 是「焦点在别处」的约定类（主屏三面板导航用）——挂着它光标
  行不亮，焦点回来才亮

不认识任何屏：要屏做事就 post_message（见 ui/widgets.py 的 FeedListView）。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from itertools import accumulate
from typing import Any, ClassVar

from rich.style import Style
from textual import events
from textual.binding import Binding
from textual.color import Color
from textual.geometry import Region, Size
from textual.message import Message
from textual.reactive import reactive
from textual.scroll_view import ScrollView
from textual.strip import Strip

from feedscope.core.models import FeedItem
from feedscope.ui import Bindings
from feedscope.ui.list_render import Columns, Row, RowStyle, layout_row, row_strip

# 翻页时相邻两页重叠的行数：视口最后一行（下一页从它开始）留作承接，连着翻不断片
PAGE_OVERLAP = 1


class VirtualList(ScrollView, can_focus=True):
    """条目列表：行是数据，只画视口里看得见的那几行。"""

    BINDINGS: ClassVar[Bindings] = [
        Binding("up", "cursor_up", "bindings.move", show=False),
        Binding("down", "cursor_down", "bindings.move", show=False),
        Binding("home", "cursor_home", "bindings.page_home", show=False),
        Binding("end", "cursor_end", "bindings.page_end", show=False),
        Binding("pageup", "cursor_page_up", "bindings.page_up", show=False),
        Binding("pagedown", "cursor_page_down", "bindings.page_down", show=False),
        Binding("enter", "select_cursor", "bindings.open_item", show=False),
    ]

    # Keep comments ASCII: these are style constants, not UI text.
    DEFAULT_CSS = """
    VirtualList {
        background: $surface;
        overflow-x: hidden;
        overflow-y: auto;
        &:focus { background-tint: $foreground 5%; }
        & > .vlist--cursor {
            color: $block-cursor-blurred-foreground;
            background: $block-cursor-blurred-background;
            text-style: $block-cursor-blurred-text-style;
        }
        /* focused list: full-strength cursor (the look ListView ships with) */
        &:focus > .vlist--cursor {
            color: $block-cursor-foreground;
            background: $block-cursor-background;
            text-style: $block-cursor-text-style;
        }
        & > .vlist--hover { background: $block-hover-background; }
        & > .vlist--mark { color: $primary; }
        & > .vlist--cursor-mark { color: $block-cursor-foreground; }
        & > .vlist--muted { color: $text-muted; }
        & > .vlist--meta { text-style: dim; }
        & > .vlist--read { color: $text-muted; }
        /* focus is elsewhere in the screen: no visible cursor, the dot stays blue.
           Declared after the :focus rule on purpose (same specificity, later wins). */
        &.pane-aside > .vlist--cursor {
            background: transparent;
            color: $foreground;
            text-style: none;
        }
        &.pane-aside > .vlist--cursor-mark { color: $primary; }
        & > .vlist--row { color: $foreground; }
    }
    """

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "vlist--cursor",
        "vlist--cursor-mark",
        "vlist--hover",
        "vlist--mark",
        "vlist--meta",
        "vlist--muted",
        "vlist--read",
        "vlist--row",
    }

    # 光标行（行集里的下标）；行集空为 None
    index: reactive[int | None] = reactive(None)

    class Highlighted(Message):
        """光标行变了。index 是发消息那一刻的光标行（行集空为 None）——消息是
        异步送达的，宿主要读「现在」的光标请取 control.index。"""

        def __init__(self, virtual_list: VirtualList, index: int | None) -> None:
            self.virtual_list = virtual_list
            self.index = index
            super().__init__()

        @property
        def control(self) -> VirtualList:
            return self.virtual_list

    class Selected(Message):
        """光标行被「打开」了（Enter / 鼠标点击）。"""

        def __init__(self, virtual_list: VirtualList, index: int) -> None:
            self.virtual_list = virtual_list
            self.index = index
            super().__init__()

        @property
        def control(self) -> VirtualList:
            return self.virtual_list

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rows: list[Row] = []
        self.columns = Columns()
        # 每一行首行在整张表里的行号（前缀和，比行数多一项，末项 = 内容总高）
        self._starts: list[int] = [0]
        # 行是按多宽的内容区折的（-1 = 还没折过）；_laid = 已经按它折到第几行
        self._width = -1
        self._laid = 0
        self._styles: dict[str, RowStyle] = {}  # 解析过的行样式（见 _row_style）
        self._hover: int | None = None  # 鼠标底下那一行
        self._mouse_y: int | None = None  # 鼠标在内容区的行；None = 鼠标不在列表上

    # ---- 行集 ----

    def set_rows(
        self,
        rows: Sequence[Row],
        *,
        index: int | None = None,
        columns: Columns | None = None,
        anchor: int | None = None,
    ) -> None:
        """整表换行集（首画 / 刷新 / 过滤态重排）：光标落 index（夹取，行集空为
        None），视口滚到光标行；给了 anchor 就改让第 anchor 行顶在视口顶上（追加
        触发的重排用它把视口还回原位）。

        只报一次光标变化：行集在光标脚下换过，宿主镜像的「选中是哪条」要重新对。"""
        self.rows = list(rows)
        if columns is not None:
            self.columns = columns
        self._width = -1  # 行与列都换了：全部重折
        self.set_reactive(VirtualList.index, self._clamp(index))
        self._sync_layout()
        self.refresh()
        self._cursor_changed()
        if anchor is not None:
            self.scroll_to_row(anchor, top=True)

    def add_rows(self, rows: Sequence[Row]) -> None:
        """把行接在列表后面（滚动补货）：只折新进来的行，光标不动。"""
        if not rows:
            return
        first = self._starts[-1]
        self.rows.extend(rows)
        self._sync_layout(keep_top=True)
        self.refresh_lines(first, self._starts[-1] - first)

    def clear(self) -> None:
        self.set_rows(())

    def set_columns(self, columns: Columns) -> None:
        """换列宽（标题列跟着变宽窄，全部重折）；视口顶上那一行留在顶上。"""
        if columns != self.columns:
            self.columns = columns
            self._width = -1
            self._sync_layout(keep_top=True)
            self.refresh()

    def mark_row(self, index: int, unread: bool) -> None:
        """改一行的已读态并重画它（圆点与标题置灰都看这个态）。"""
        if 0 <= index < len(self.rows):
            self.rows[index].unread = unread
            self._repaint_row(index)

    def mark_item(self, item: FeedItem, unread: bool) -> None:
        """同上，按条目身份（source, id）找行；行集里没有就什么都不做。身份是键
        不是对象——别的屏回写时传来的可能是快照副本，对象比对会失配。"""
        for index, row in enumerate(self.rows):
            if row.item.source == item.source and row.item.id == item.id:
                self.mark_row(index, unread)
                return

    # ---- 几何 ----

    @property
    def current(self) -> FeedItem | None:
        """光标行的条目；行集空为 None。"""
        return self.rows[self.index].item if self.index is not None else None

    @property
    def content_height(self) -> int:
        """已上屏内容的高度 = 各行行高之和。行高是算出来的，行集一换就作数——
        滚动加载引擎据此判补不补货，不必等布局（见 ui/scroll_load.ScrollLoad）。"""
        return self._starts[-1]

    def row_at(self, line: int) -> int | None:
        """内容区第 line 行（0 起）落在哪一行上；超出内容为 None。"""
        if line < 0 or line >= self._starts[-1]:
            return None
        return bisect_right(self._starts, line) - 1

    @property
    def top_row(self) -> int | None:
        """视口顶上是第几行（行集空为 None）。"""
        return self.row_at(self.scroll_offset.y)

    def scroll_to_row(self, index: int | None, *, top: bool = False) -> None:
        """把第 index 行滚进视口（top = 让它顶到视口顶上）。瞬时，不做动画。"""
        if index is None or not self.is_mounted or index >= len(self.rows):
            return
        self.scroll_to_region(
            Region(0, self._starts[index], max(self._width, 1), self.rows[index].height),
            animate=False,
            force=True,
            top=top,
            x_axis=False,
            immediate=True,
        )

    def _content_width(self) -> int:
        """列表内容区此刻的宽（滚动条此刻在的话已扣掉它）；没上屏 / 没量过尺寸为 0。"""
        if not self.is_mounted or not self.container_size:
            return 0
        return self.scrollable_content_region.width

    def _wrap_width(self) -> int:
        """行该按多宽折：一律按「滚动条占着位」算——auto 的滚动条此刻不在也先扣掉它
        那两格。内容超一屏它就会出来，按窄的折一遍就对，长列表不必折两遍；折完它
        其实没出来（内容不满一屏），_sync_layout 再按真宽补折一遍，那点行数不心疼。
        反过来先按宽的折，长列表每次都要折两遍。没上屏 / 没量过尺寸给 0（折行宽走
        兜底，见 layout.title_col_width）。"""
        if not self.is_mounted or not self.container_size:
            return 0
        width = self.scrollable_content_region.width
        if self.styles.overflow_y == "auto" and not self.show_vertical_scrollbar:
            width -= self.styles.scrollbar_size_vertical
        return width

    def measure(self, rows: Sequence[Row], columns: Columns | None = None) -> int:
        """这批行放进列表会有多高——不上屏、不存，折完即弃（rows 得是调用方新建的，
        会被就地折好）。问这个的多半是新内容还没换上来、要判它够不够一屏（首屏攒批，
        见 FeedFlow.content_height）：按「滚动条占着位」的宽算，新内容够长它才在，估
        出来的高度只会偏多，不会让首屏铺不满。"""
        columns = self.columns if columns is None else columns
        return sum(layout_row(row, columns, self._wrap_width()) for row in rows)

    def _sync_layout(self, *, keep_top: bool = False) -> None:
        """版式跟上现状：内容区宽变了（或行 / 列变了）就重折，再更新可滚动高度。

        滚动条出没取决于高度，高度又取决于宽度——所以先按 _wrap_width 的预判折，
        折完对一下真宽，不对（预判错了）再折一遍就稳。「宽变没变」按真宽比：短列表
        补折之后折行宽是整宽、预判值是窄两格，拿预判值比会每次都判成变了，一行一
        重折。keep_top：整表重折过就把原先顶上那一行送回顶上——行高变了，同一个
        滚动位置对着的已经不是原来那一行。"""
        if self._content_width() == self._width and self._laid == len(self.rows):
            return  # 什么都没变
        top = self.top_row
        width = self._wrap_width()
        reflowed_all = False
        for _ in range(2):
            if width != self._width:
                start, reflowed_all = 0, True  # 宽（或整表）变了：全部重折
            else:
                start = self._laid  # 只是追加了行：折没折过的
            self._width = width
            self._reflow(start)
            self._update_virtual()  # 可滚动高度一更新，滚动条出没就定了
            if width == (actual := self._content_width()):
                break
            width = actual  # 预判错了（滚动条其实没出来）：按真宽再来一遍
        # 只有整表重折过才把顶上那一行送回去：只是追加了行，视口本来就没动（这时
        # 硬对齐行首反倒会把滚到半行里的视口拽一下）
        if keep_top and reflowed_all and top is not None:
            self.scroll_to_row(top, top=True)
        self._sync_hover()  # 行集 / 行高变了：鼠标底下压着的可能是另一行了

    def _size_updated(
        self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True
    ) -> bool:
        """尺寸刚定、还没画：这一刻内容区宽已经是新的了，在这里重折并把原先顶上那一
        行送回顶上。等 Resize 事件就晚了——它要等这一帧画完才送达，第一帧已经按新宽
        画歪了（滚动位置对着的换成了别的行）。"""
        resized = super()._size_updated(size, virtual_size, container_size, layout)
        self._sync_layout(keep_top=True)
        return resized

    def _reflow(self, start: int) -> None:
        """折第 start 行起的行（没折过的那些），重算各行首行的行号。"""
        for row in self.rows[start:]:
            layout_row(row, self.columns, self._width)
        self._laid = len(self.rows)
        self._starts = list(accumulate((row.height for row in self.rows), initial=0))

    def _update_virtual(self) -> None:
        virtual = Size(self._width, self._starts[-1])
        if self.is_mounted and virtual != self.virtual_size:
            self.virtual_size = virtual
            self._scroll_update(virtual)

    # ---- 光标 ----

    def _clamp(self, index: int | None) -> int | None:
        if index is None or not self.rows:
            return None
        return min(max(index, 0), len(self.rows) - 1)

    def validate_index(self, index: int | None) -> int | None:
        return self._clamp(index)

    def watch_index(self, old: int | None, new: int | None) -> None:
        if old == new:
            return  # 挂载时框架拿初值对初值调一次 watcher：光标没动，不报
        self._repaint_row(old)
        self._repaint_row(new)
        self._cursor_changed()

    def _cursor_changed(self) -> None:
        self.scroll_to_row(self.index)
        self.post_message(self.Highlighted(self, self.index))

    def _repaint_row(self, index: int | None) -> None:
        if index is not None and index < len(self.rows):
            self.refresh_lines(self._starts[index], self.rows[index].height)

    def action_select_cursor(self) -> None:
        if self.index is not None:
            self.post_message(self.Selected(self, self.index))

    def action_cursor_up(self) -> None:
        if self.rows:
            self.index = len(self.rows) - 1 if self.index is None else self.index - 1

    def action_cursor_down(self) -> None:
        if self.rows:
            self.index = 0 if self.index is None else self.index + 1

    def action_cursor_home(self) -> None:
        if self.rows:
            self.index = 0
            self.scroll_to(y=0, animate=False, immediate=True)

    def action_cursor_end(self) -> None:
        if self.rows:
            self.index = len(self.rows) - 1
            self.scroll_to(y=self.max_scroll_y, animate=False, immediate=True)

    def action_cursor_page_down(self) -> None:
        """下一页：视口最后一行（留 PAGE_OVERLAP 行承接）上 / 之后开始的第一行顶到
        视口顶上，光标落在它上面；再往下没有了就把光标给末行。"""
        if not self.rows:
            return
        view_h = self.scrollable_content_region.height
        last = self.scroll_offset.y + view_h - PAGE_OVERLAP
        row = min(bisect_left(self._starts, last, 0, len(self.rows)), len(self.rows) - 1)
        self.index = row
        self.scroll_to_row(row, top=True)

    def action_cursor_page_up(self) -> None:
        """上一页：下一页的逆——回到那一页去，再按下一页能原路回来（页顶对齐到
        行首）；光标落在上一页的末行（紧挨着原先顶上那一行的上面那行，整行在视口
        里）。上面没有了就把光标给首行。"""
        if not self.rows:
            return
        row = self.top_row
        if not row:
            self.index = 0
            return
        view_h = self.scrollable_content_region.height
        # 这一页的末行之后要留出承接行：页顶落在「原页顶往上一屏、再让出一行」那行
        line = max(self._starts[row] - view_h + PAGE_OVERLAP, 0)
        top = self.row_at(line) or 0
        self.index = max(row - 1, 0)
        self.scroll_to(y=self._starts[top], animate=False, immediate=True)

    def jump_unread(self, is_read: Callable[[FeedItem], bool], delta: int) -> bool:
        """沿 delta 方向环扫一圈找首条未读：命中即选中并返回 True（视口跟过去）；
        一圈无未读 / 空表返回 False（调用方给反馈）。主屏与本地列表屏共用。"""
        if not self.rows:
            return False
        cur = self.index or 0
        for step in range(1, len(self.rows) + 1):
            i = (cur + delta * step) % len(self.rows)
            if not is_read(self.rows[i].item):
                self.index = i
                return True
        return False

    def step_to(
        self,
        delta: int,
        *,
        readable: Callable[[FeedItem], bool],
        is_read: Callable[[FeedItem], bool],
        unread_only: bool = False,
    ) -> FeedItem | None:
        """沿 delta 方向推进到下一条「可读」的行：同步光标并返回它；到边 / 空表
        不动光标、返回 None（调用方给反馈）。unread_only 时只停在未读的可读行上
        （newsboat 的 next-unread：读着一篇直接跳到下一篇没读过的）。

        可读 = readable(it)（Enter 会进终端详情的类型——阅读流要留在终端里，
        阅读中突然弹出浏览器是事故）。不在这里计已读：调用方拿到目标后按自己的
        动线标记（主屏还要顺手记续读位置）。"""
        if self.index is None:
            return None
        for idx in range(self.index + delta, len(self.rows) if delta > 0 else -1, delta):
            it = self.rows[idx].item
            if not readable(it):
                continue
            if unread_only and is_read(it):
                continue
            self.index = idx
            return it
        return None

    # ---- 画 ----

    def render_line(self, y: int) -> Strip:
        self._sync_layout()  # 保险：宽度变化没经过 Resize 的那种
        width = self._content_width()
        line = self.scroll_offset.y + y
        index = self.row_at(line)
        if index is None:
            return Strip.blank(width, self._row_style("row").row)
        if index == self.index:
            state = "cursor"
        elif index == self._hover:
            state = "hover"
        else:
            state = "row"
        return row_strip(
            self.rows[index],
            line - self._starts[index],
            width,
            self.columns,
            self._row_style(state),
        )

    def notify_style_update(self) -> None:
        self._styles.clear()  # 样式重算过（改类 / 焦点变 / 换主题）：解析过的行样式作废
        self.refresh()
        super().notify_style_update()

    def _row_style(self, state: str) -> RowStyle:
        """一行在 state（row / cursor / hover）下的 Rich 样式：状态色打底，圆点 /
        源名 / 时间 / 元信息 / 已读标题各叠在上面（叠法见 _over）。"""
        style = self._styles.get(state)
        if style is None:
            base = self.get_component_rich_style(f"vlist--{state}")  # 全量：含继承与半透明合成
            style = self._styles[state] = RowStyle(
                row=base,
                mark=self._over(base, "vlist--cursor-mark" if state == "cursor" else "vlist--mark"),
                muted=self._over(base, "vlist--muted"),
                meta=self._over(base, "vlist--meta"),
                read=self._over(base, "vlist--read"),
            )
        return style

    def _over(self, base: Style, role: str) -> Style:
        """把一个角色的规则（颜色 / 字型）叠在状态样式 base 上。

        颜色按这一行的底色合成出实色：主题里的灰与光标前景都是「auto N%」——先按底色
        取对比色（黑或白）再按透明度混上去，落在普通行上是灰、落在蓝色光标行上是
        深一档的蓝。Textual 给的「不含继承」那半个样式两样都丢了（auto 与透明度都没
        了，成了纯白），所以取规则里的颜色自己合（算法同 DOMNode.rich_style）。"""
        rules = self.get_component_styles(role)
        style = base
        if rules.has_rule("color") and base.bgcolor is not None:
            bg = Color.from_rich_color(base.bgcolor)
            color = rules.color
            if rules.auto_color:
                color = bg.get_contrast_text(color.a)
            style += Style.from_color(color=(bg + color).rich_color)
        return style + rules.text_style

    # ---- 鼠标 ----

    async def _on_click(self, event: events.Click) -> None:
        """点一行 = 选中并打开（与 ListView 同一条动线）。"""
        row = self.row_at(self.scroll_offset.y + event.y)
        if row is None:
            return
        self.focus()
        self.index = row
        self.action_select_cursor()

    def _on_mouse_move(self, event: events.MouseMove) -> None:
        self._mouse_y = event.y  # 记下鼠标在哪：内容在它底下动的时候要重算
        self._sync_hover()

    def _on_leave(self, event: events.Leave) -> None:
        self._mouse_y = None
        self._set_hover(None)

    def _sync_hover(self) -> None:
        """悬停行 = 此刻压在鼠标底下的那一行。鼠标没动而内容动了（滚轮 / 键盘滚动、
        行集换了、改宽重折）也要重算——不然亮着的是已经滚开的那一行，鼠标底下那行
        反而不亮，直到鼠标再动一下（终端的滚轮事件后面不一定跟一次移动事件）。"""
        y = self._mouse_y
        self._set_hover(None if y is None else self.row_at(self.scroll_offset.y + y))

    def _set_hover(self, hover: int | None) -> None:
        if hover != self._hover:
            self._repaint_row(self._hover)
            self._hover = hover
            self._repaint_row(hover)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._sync_hover()  # 内容在静止的鼠标底下走了
