"""本地列表屏的共享骨架：数据全在本地内存的跨源条目列表（收藏屏 / 搜索屏）。

两张屏是同一台机器——换行集、退回时重建、行首已读圆点、Enter 进详情或跳浏览器、
←/→ 换篇与 ]/[ 换未读、/ 标题过滤。此前是两份平行实现，并已开始漂移（收藏屏标
已读后就地刷圆点、搜索屏要等退回才刷；重建一个走合并式调度、一个走 exclusive
worker）。机械件全部收在这里，子类只剩「数据从哪来、空态与状态行写什么、屏上还有
什么控件」：

    LIST_ID / EMPTY_ID              列表与空态提示控件的 id（compose 里要有）
    _rows()                         全量行集原料（收藏时间序 / 搜索命中序）
    _reload()                       重建前重取数据（收藏屏每次读快照；默认无事可做）
    _empty_text() / _status_text()  两段文案
    _data_ready()                   数据就位才重建（搜索屏的条目表是异步读的）

行↔条目的唯一映射是列表自己（ui/virtual_list.VirtualList）：行集（_rows()，或 /
过滤后的子集）经 make_rows 一次全量进列表——行是数据不是部件，几千条也只是一次
折行，不必分页（从前 ListView 不虚拟化，才有 Ctrl+N 逐页放量）。寻址一律问列表
（current / step_to / jump_unread / mark_item），别处不留第二份下标。
"""

from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING, ClassVar

from textual.screen import Screen
from textual.widgets import Label

from feedscope.core.i18n import t
from feedscope.core.models import FeedItem
from feedscope.core.registry import all_sources
from feedscope.core.source import UNKNOWN_SOURCE, Source
from feedscope.ui import feedback, tui_of
from feedscope.ui.dialogs import ask_title_filter
from feedscope.ui.launch import copy_link, open_link
from feedscope.ui.layout import cross_source_tag, cross_source_widths, time_col_width
from feedscope.ui.list_render import Columns, Row, make_rows
from feedscope.ui.screens.detail import DetailScreen
from feedscope.ui.virtual_list import VirtualList

if TYPE_CHECKING:
    from feedscope.ui.app import FeedScopeApp  # 运行时导入会与 app.py 成环


class LocalListScreen(Screen[None]):
    """本地列表屏基类：换行集 / 已读同步 / 换篇与未读导航的唯一实现。"""

    LIST_ID: ClassVar[str] = ""  # 列表控件 id
    EMPTY_ID: ClassVar[str] = ""  # 空态提示控件 id（构造处 markup=False：会拼入用户过滤词）

    def __init__(self) -> None:
        super().__init__()
        self._sources: dict[str, Source] = {}  # 全注册表（含已停用源），挂载时解析一次
        self._columns = Columns()  # 三列宽，按全量行集算（重建时刷新）
        # / 标题过滤（会话级，同主屏）：None = 未过滤。行集走 _shown()，
        # _rows() 保持全量（快照 / 计数 / 同步主屏都不受影响）
        self._filter: str | None = None
        self._prev_sub_title: str | None = None  # 退屏恢复（同 ReadingScreen）

    @property
    def _tui(self) -> FeedScopeApp:
        """self.app 的收窄视图（cast 收口在 ui.tui_of），同主屏家族。"""
        return tui_of(self)

    # ---- 子类提供的差异 ----

    @abstractmethod
    def _rows(self) -> list[FeedItem]:
        """全量行集原料（行序即列表序）。"""

    def _reload(self) -> None:
        """每次重建前重取数据（数据会变的屏覆写；默认无事可做）。"""

    @abstractmethod
    def _empty_text(self) -> str:
        """空态提示文案（纯文本出口）。"""

    @abstractmethod
    def _status_text(self, total: int) -> str:
        """Header 副标题（状态行）：total = 行集条数（全量都在屏上）。"""

    def _data_ready(self) -> bool:
        """数据就位才值得重建；异步装数据的屏覆写。"""
        return True

    def _remember_context(self) -> None:
        """挂载时：解析全注册表（收藏 / 结果条目的源可能已被 F2 停用——停用只是不出现在
        主屏，注册表仍在），记下副标题（退屏恢复）。"""
        self._sources = {s.source_id: s for s in all_sources()}
        self._prev_sub_title = self.app.sub_title

    # ---- 行集（行↔条目的唯一映射是列表；这里只管把原料做成行）----

    def _shown(self) -> list[FeedItem]:
        """当前该进列表的行集（/ 过滤态 = 标题匹配子集）。"""
        rows = self._rows()
        if not self._filter:
            return rows
        return [it for it in rows if self._filter in it.title.lower()]

    def _list_view(self) -> VirtualList:
        return self.query_one(f"#{self.LIST_ID}", VirtualList)

    def _empty_label(self) -> Label:
        return self.query_one(f"#{self.EMPTY_ID}", Label)

    def _source_of(self, it: FeedItem) -> Source:
        """条目自己的源；注册表里已不存在的（源下架）用占位源。"""
        return self._sources.get(it.source, UNKNOWN_SOURCE)

    def _is_read(self, it: FeedItem) -> bool:
        return self._tui.state.is_read(it.source, it.id)

    def _is_unread(self, it: FeedItem) -> bool:
        """未读是持久态：只在打开（或手动切回）时变。"""
        return not self._is_read(it)

    def _current(self) -> FeedItem | None:
        return self._list_view().current

    def make_rows(self, items: list[FeedItem]) -> list[Row]:
        """条目 -> 行数据：源、源名列文本、已读态都按「各条目自己的源」算（跨源列表）。"""
        return make_rows(
            items,
            self._source_of,
            unread=self._is_unread,
            tag=lambda it: cross_source_tag(it, self._sources),
        )

    def _measure(self, rows: list[FeedItem]) -> Columns:
        """全量行集的三列宽（源名列 / 元信息列 / 时间列）。"""
        tag, meta = cross_source_widths(rows, self._sources)
        return Columns(meta=meta, tag=tag, time=time_col_width(rows))

    # ---- 渲染 ----

    def _rerender(self) -> None:
        """请求一次整屏重建（挂载 / resume / 过滤变化共用入口）。"""
        if not self._data_ready():
            self._update_status()
            return
        self._rebuild()

    def _rebuild(self) -> None:
        """按当前数据重建列表（挂载 / ScreenResume / 过滤变化后；保留光标位）。

        同步完成（行不是部件，换行集没有挂一半的中间态）：两次重建不可能交错，
        不需要再排队。"""
        self._reload()
        view = self._list_view()
        shown = self._shown()
        self._columns = self._measure(self._rows())  # 列宽按全量行集算
        view.set_rows(self.make_rows(shown), index=0 if view.index is None else view.index,
                      columns=self._columns)
        empty = self._empty_label()
        if shown:
            empty.display = False
        else:
            empty.update(self._empty_text())  # 空态提示是纯文本出口（Label 构造处 markup=False）
            empty.display = True
        self._update_status()

    def _update_status(self) -> None:
        self.app.sub_title = self._status_text(len(self._shown()))

    # ---- 生命周期 ----

    def on_screen_resume(self) -> None:
        # 详情屏退回：已读圆点 / 在详情里取消的收藏都要反映（收藏屏 _reload 重读快照）
        self._rerender()

    def on_unmount(self) -> None:
        if self._prev_sub_title is not None:
            self.app.sub_title = self._prev_sub_title

    # ---- 已读（与主屏同语义；标记后同步主屏同一行）----

    def _mark_read(self, item: FeedItem) -> None:
        """打开即已读（Enter / Ctrl+O / ←→ 换篇）：本屏行圆点就地刷新，并同步主屏
        同一条目的行圆点与边栏角标（主屏无 resume 重建，靠这里代更新）。"""
        self._tui.state.mark_read(item.source, item.id)
        self._update_row_mark(item)
        if (main := self._tui.main) is not None:
            main._sync_after_read(item)  # 含过滤态重画；不在主列表则 no-op

    def _update_row_mark(self, item: FeedItem) -> None:
        """单行圆点就地重算：列表按条目身份（source, id）寻址（主屏同名方法同一条路）。"""
        self._list_view().mark_item(item, self._is_unread(item))

    # ---- 键位动作 ----

    def action_nav_enter(self) -> None:
        self._list_view().action_select_cursor()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_copy_link(self) -> None:
        """Ctrl+Y：复制当前条目的链接（本地快照里的 url，不依赖源在线）。"""
        item = self._current()
        if item is None:
            feedback.info(self, t("main.toast_no_selection"))
            return
        copy_link(self, item.url)

    def action_open_browser(self) -> None:
        item = self._current()
        if item is None:
            feedback.info(self, t("main.toast_no_selection"))
            return
        self._mark_read(item)
        open_link(self, item.url)

    def action_toggle_read(self) -> None:
        """Ctrl+R：当前条目切回未读 / 标已读（主列表同键同义，主屏同一行同步）。"""
        item = self._current()
        if item is None:
            feedback.info(self, t("main.toast_no_selection"))
            return
        read = self._tui.state.toggle_read(item.source, item.id)
        feedback.info(self, t("main.toast_marked_read" if read else "main.toast_marked_unread"))
        self._update_row_mark(item)
        if (main := self._tui.main) is not None:
            main._sync_after_read(item)

    def action_next_unread(self) -> None:
        self._jump_unread(+1)

    def action_prev_unread(self) -> None:
        self._jump_unread(-1)

    def _jump_unread(self, delta: int) -> None:
        """环扫到下一条未读（本体在 VirtualList.jump_unread，与主屏共用）。"""
        if not self._list_view().jump_unread(self._is_read, delta):
            feedback.info(self, t("main.no_unread"))

    def action_title_filter(self) -> None:
        """/：标题过滤（会话级，同主屏语义）：Enter 设词/空提交清除/Esc 不变。"""
        self.run_worker(self._title_filter_flow(), exclusive=True)

    async def _title_filter_flow(self) -> None:
        new = await ask_title_filter(self, self._filter)  # 问答与 toast 收口在 dialogs
        if new == self._filter:
            return
        self._filter = new
        self._rerender()

    def on_virtual_list_selected(self, event: VirtualList.Selected) -> None:
        if event.control.id != self.LIST_ID:
            return
        item = self._current()
        if item is not None:
            self._open_item(item)

    def _open_item(self, item: FeedItem) -> None:
        """Enter：能进终端详情就进（收藏时存过详情的条目，即使源已打不开它——源下架 /
        类型不再进详情——也进详情屏回退显示存档），否则跳浏览器。"""
        self._mark_read(item)  # 进详情与浏览器兜底都是「打开」
        source = self._source_of(item)
        # 判据收口在 Source.opens_detail（与主屏共用）
        if source.opens_detail(item) or self._tui.state.archive_of(item) is not None:
            # 跨源列表：相邻条目可能来自别的源，详情屏按条目重新取源
            self.app.push_screen(
                DetailScreen(
                    item,
                    source,
                    self.step_readable,
                    step_unread=self.step_unread,
                    source_of=self._source_of,
                )
            )
        else:
            open_link(self, item.url)

    # ---- 详情屏 ←/→ 与 ]/[ 的供给端 ----

    def step_readable(self, delta: int) -> FeedItem | None:
        """详情屏 ←/→ 的供给端（镜像主屏 step_readable_item）：沿行集推进到下一条
        可进终端详情的条目，同步光标并计已读；没有可读目标时返回 None。"""
        return self._step(delta, unread_only=False)

    def step_unread(self, delta: int) -> FeedItem | None:
        """详情屏 ]/[ 的供给端：只停在未读的可读条目上。"""
        return self._step(delta, unread_only=True)

    def _step(self, delta: int, *, unread_only: bool) -> FeedItem | None:
        target = self._list_view().step_to(
            delta,
            readable=lambda it: self._source_of(it).opens_detail(it),
            is_read=self._is_read,
            unread_only=unread_only,
        )
        if target is not None:
            self._mark_read(target)
        return target
