"""桩源与桩 loader：驱动 TUI 与跨源列表的测试（注册由 fixture / 用例手动完成）。

模块级不用 @register——那会把测试源泄漏进全局注册表，污染其他测试模块；
要用哪个桩，由各子树 conftest.py 的 fixture 或用例自己 install。
"""

from __future__ import annotations

from typing import ClassVar

from feedscope.core.errors import SourceError
from feedscope.core.loaders import (
    CommentLoader,
    DetailLoader,
    FeedLoader,
    StaticDetailLoader,
    StaticFeedLoader,
)
from feedscope.core.models import Answer, Comment, DetailDoc, FeedItem
from feedscope.core.source import Source

# ---- 基础桩：条目 / loader / 详情（StubSource 家族）----


def stub_item(i: int, kind: str = "", meta: str = "") -> FeedItem:
    title = f"第{i}条标题，附带一段足够长用来触发折行的中文文本……"
    return FeedItem(
        source="stub",
        id=f"i{i}",
        title=title * 2,
        url=f"https://example.com/{i}",
        kind=kind,
        meta=meta,
    )


class StubFeedLoader(FeedLoader):
    def __init__(self, items: list[FeedItem], more: list[FeedItem]) -> None:
        self.items = list(items)
        self._more = more
        self._done = False

    @property
    def done(self) -> bool:
        return self._done

    async def load_more(self) -> list[FeedItem]:
        if not self._more:
            self._done = True
            return []
        new, self._more = self._more, []
        self.items.extend(new)
        return new

    async def close(self) -> None:
        pass


class PagedFeedLoader(FeedLoader):
    """逐批翻页的 loader：batches 一批批给完才算到头（HN / X 这类真翻页源的形态）。

    loads 记 load_more 被调过几次：断言「没有多发请求」「停手后不再重试」用。
    """

    def __init__(self, first: list[FeedItem], *batches: list[FeedItem]) -> None:
        self.items = list(first)
        self._batches = [list(batch) for batch in batches]
        self.loads = 0

    @property
    def done(self) -> bool:
        return not self._batches

    async def load_more(self) -> list[FeedItem]:
        self.loads += 1
        if not self._batches:
            return []
        batch = self._batches.pop(0)
        self.items.extend(batch)
        return batch

    async def close(self) -> None:
        pass


def short_answer(i: int) -> Answer:
    """一行正文的短楼层：详情屏首批铺不满视口的夹具。"""
    return Answer(f"短答{i}", "", f"短回答 {i}。")


def short_comment(i: int) -> Comment:
    """一行正文的短评论（同 short_answer）。"""
    return Comment(f"短评{i}", "", f"短评论 {i}。")


class PagedDetailLoader(DetailLoader):
    """逐批翻页的详情 loader（PagedFeedLoader 的楼层版）：首批之外每批给一批
    短楼层，给完才算到头；comments 是回答屏评论层的同形批次。loads 记
    load_more 被调过几次。"""

    def __init__(
        self,
        first: list[Answer],
        *batches: list[Answer],
        comments: list[list[Comment]] | None = None,
    ) -> None:
        self.doc = DetailDoc(title="分页问题标题", answers=list(first))
        self._batches = [list(batch) for batch in batches]
        self._comments = comments if comments is not None else [[short_comment(0), short_comment(1)]]
        self.loads = 0

    @property
    def done(self) -> bool:
        return not self._batches

    async def load_more(self) -> list[Answer]:
        self.loads += 1
        if not self._batches:
            return []
        batch = self._batches.pop(0)
        self.doc.answers.extend(batch)
        return batch

    async def open_comments(self, index: int) -> PagedCommentsLoader:
        return PagedCommentsLoader(*self._comments)

    async def close(self) -> None:
        pass


class PagedCommentsLoader(CommentLoader):
    """评论层版（同 PagedDetailLoader）。"""

    def __init__(self, first: list[Comment], *batches: list[Comment]) -> None:
        self.comments = list(first)
        self._batches = [list(batch) for batch in batches]
        self.loads = 0

    @property
    def done(self) -> bool:
        return not self._batches

    async def load_more(self) -> list[Comment]:
        self.loads += 1
        if not self._batches:
            return []
        batch = self._batches.pop(0)
        self.comments.extend(batch)
        return batch

    async def close(self) -> None:
        pass


class StubCommentsLoader:
    """评论层 stub：首批 2 条（含子回复），n 再给 1 条，之后到头。"""

    def __init__(self) -> None:
        self.comments = [
            Comment("评论甲", "赞 3", "评论内容甲。", "5 小时前",
                    replies=[Comment("楼中楼", "", "子回复内容。", "4 小时前")]),
            Comment("评论乙", "", "评论内容乙。", "3 小时前"),
        ]
        self._more = [Comment("评论丙", "赞 1", "翻页评论内容。", "1 小时前")]
        self._done = False

    @property
    def done(self) -> bool:
        return self._done

    async def load_more(self) -> list[Comment]:
        if not self._more:
            self._done = True
            return []
        new, self._more = self._more, []
        self.comments.extend(new)
        return new

    async def close(self) -> None:
        pass


class EmptyCommentsLoader:
    """评论首载为空但没到头（网慢）：驱动「空态在 resize 重排后不能退回加载中」。"""

    def __init__(self) -> None:
        self.comments: list[Comment] = []
        self.done = False

    async def load_more(self) -> list[Comment]:
        return []

    async def close(self) -> None:
        pass


class StubDetailLoader(DetailLoader):
    def __init__(self) -> None:
        self.doc = DetailDoc(
            title="存根问题标题",
            meta="42 个回答 · 1234 浏览",
            description_md=(
                "# 一级标题行\n## 二级标题行\n"
                "描述正文，**包含粗体**与[链接](https://example.com)，验证折行不拆标记。"
            ),
            answers=[
                Answer(f"作者{i}", f"赞 {i}", f"回答正文第 {i} 条。" + "很长很长的内容，" * 60,
                       comment_count=f"{10 + i} 条评论")
                for i in range(3)
            ],
        )
        # 首批已溢出视口（可滚到末尾再按 Ctrl+N）；第二批也高，确保「Ctrl+N 后视口不动」的
        # 断言能把「不滚动」与「scroll_end / 顶对齐」两类跳屏行为区分开
        self._batches = [
            [Answer(f"作者{3 + i}", "", "第二批回答。" + "很长的后续内容，" * 200) for i in range(2)]
        ]

    @property
    def done(self) -> bool:
        return not self._batches

    async def load_more(self) -> list[Answer]:
        if not self._batches:
            return []
        batch = self._batches.pop(0)
        self.doc.answers.extend(batch)
        return batch

    async def open_comments(self, index: int) -> StubCommentsLoader:
        return StubCommentsLoader()

    async def close(self) -> None:
        pass


def stub_first_batch() -> list[FeedItem]:
    """基础桩的首批三条：类型各异——topic 进详情、video 跳浏览器、无类型放热度。"""
    return [stub_item(0, "topic", "3回复"), stub_item(1, "video", "up主"), stub_item(2, "", "42热度")]


class StubSource(Source):
    """注册由 stub_registry fixture 手动完成：模块级 @register 会把测试源泄漏进
    全局注册表，污染其他测试模块。

    一页到头的小流（知乎热榜 / V2EX 形态）：首批之后没有更多，所以主屏启动时
    不会自动补货，条数稳定在 3——与补货无关的用例靠它等「列表加载完」。要翻页
    （Ctrl+N、滚动预取）的用例用 StubSourcePaged。"""
    source_id = "stub"
    label = "存根"
    supports_detail = True
    supports_comments = True  # 驱动第三层（回答+评论）动线
    feeds: ClassVar[list[str]] = ["one", "two"]
    feed_labels: ClassVar[dict[str, str]] = {"one": "一流", "two": "二流"}
    kind_labels: ClassVar[dict[str, str]] = {"video": "视频"}
    detail_kinds: ClassVar[frozenset[str]] = frozenset({"", "topic"})

    async def fetch_feed(self, name: str) -> list[FeedItem]:
        return stub_first_batch()

    async def open_feed(self, name: str) -> FeedLoader:
        return StaticFeedLoader(await self.fetch_feed(name))

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        return StubDetailLoader()


class StubSourcePaged(StubSource):
    """分页桩：首批 PAGE 条（含基础桩那三条，其后是可进详情的 topic 行），之后
    每次加载更多给一批 PAGE_MORE 条，给完到头。

    默认 40 条：行高 2，共 80 行，36 行终端的列表视口是 33 行——首批就铺满，而且
    离底部还有 47 行（超过一屏的预取距离），光标移动、从详情屏返回都不会触发
    预取，后面的批次留给 Ctrl+N / 真滚到底部附近去取。"""

    PAGE: ClassVar[int] = 40
    PAGE_MORE: ClassVar[int] = 2

    @classmethod
    def _page(cls, start: int, n: int) -> list[FeedItem]:
        return [stub_item(start + i, "topic", f"{start + i}回复") for i in range(n)]

    async def open_feed(self, name: str) -> FeedLoader:
        first = stub_first_batch() + self._page(3, self.PAGE - 3)
        return PagedFeedLoader(first, self._page(self.PAGE, self.PAGE_MORE))


class StubSourceShort(StubSource):
    """短楼层 / 短评论的分页桩：驱动阅读屏的滚动加载（首批没铺满就续拉、滚近
    底部预取）。列表一页到头（同基础桩）；详情首批 ANSWER_BATCH 条一行正文的
    回答，之后 ANSWER_MORE 批、每批 ANSWER_BATCH 条，给完到头；评论层同形
    （COMMENT_BATCH / COMMENT_MORE）。用例按需 monkeypatch open_detail / 类属性
    换批次形态。"""

    source_id = "stub_short"
    label = "短桩"
    ANSWER_BATCH: ClassVar[int] = 3
    ANSWER_MORE: ClassVar[int] = 4
    COMMENT_BATCH: ClassVar[int] = 2
    COMMENT_MORE: ClassVar[int] = 4

    @classmethod
    def _batches(cls, start: int, size: int, n: int, make) -> list[list]:
        """n 批、每批 size 条：[[start..], [start+size..], ...]。"""
        return [[make(start + size * b + i) for i in range(size)] for b in range(n)]

    @classmethod
    def answer_batches(cls) -> list[list[Answer]]:
        return cls._batches(0, cls.ANSWER_BATCH, 1 + cls.ANSWER_MORE, short_answer)

    @classmethod
    def comment_batches(cls) -> list[list[Comment]]:
        return cls._batches(0, cls.COMMENT_BATCH, 1 + cls.COMMENT_MORE, short_comment)

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        return PagedDetailLoader(*self.answer_batches(), comments=self.comment_batches())


class StubSourceTwo(StubSource):
    """第二个 stub 源：驱动「Tab 循环 + 顶部 tab 点击」两条切源路径。"""

    source_id = "stub2"
    label = "存根二"
    feeds: ClassVar[list[str]] = ["only"]
    feed_labels: ClassVar[dict[str, str]] = {"only": "唯一流"}

    async def fetch_feed(self, name: str) -> list[FeedItem]:
        return [stub_item(50, "topic", "9回复")]


class StubSourceNoComments(StubSource):
    """无评论层源（同 X/RSS 形态，supports_comments=False）：详情屏不该预告
    Enter 进评论——键位与尾行动线都按源能力声明退场。"""

    source_id = "stub_nc"
    label = "存根无评论"
    supports_comments = False


# ---- 失败注入桩：驱动各错误出口（列表首载 / 列表增量 / 详情首载与重试）----


class FailingFeedLoader(StubFeedLoader):
    async def load_more(self) -> list[FeedItem]:
        raise RuntimeError("模拟增量网络中断")  # 非 SourceError：验证出口补「源标签 + 动作」前缀


class FailingSource(Source):
    """失败注入源：驱动错误出口（列表首载 / 列表增量 / 详情首载 + Ctrl+N 重试）。
    注册由 failing_registry fixture 手动完成（同 StubSource，不泄漏）。"""

    source_id = "fail"
    label = "失败源"
    supports_detail = True
    feeds: ClassVar[list[str]] = ["ok", "err"]
    feed_labels: ClassVar[dict[str, str]] = {"ok": "正常流", "err": "爆炸流"}
    detail_kinds = frozenset({"", "topic"})

    async def fetch_feed(self, name: str) -> list[FeedItem]:
        return [stub_item(0, "topic", "")]

    async def open_feed(self, name: str) -> FeedLoader:
        if name == "err":
            raise SourceError("失败源 请求失败（HTTP 500）：/boom")
        return FailingFeedLoader([stub_item(0, "topic", "")], [])

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        # 首次失败、重试成功：驱动详情屏「n 原地重试」
        self._detail_tries = getattr(self, "_detail_tries", 0) + 1
        if self._detail_tries == 1:
            raise SourceError("失败源 详情打开失败（HTTP 500）")
        return StubDetailLoader()


# ---- 文档桩：详情 = 标题带「源:条目」标记的静态文档（跨源换篇用）----


def doc_item(source: str, i: int, kind: str = "") -> FeedItem:
    return FeedItem(source=source, id=f"i{i}", title=f"{source} 第{i}条", url=f"https://e.com/{source}/{i}", kind=kind)


class DocSource(Source):
    """开详情 = 一份标题带「源:条目」标记的静态文档：换篇后看标题就知道用对了源、开对了条目。
    opened 是类级记录（屏内用的是 App 自己建的实例，记在类上才读得到）。"""

    supports_detail = True
    supports_comments = False
    detail_kinds = frozenset({""})  # video 这类 Enter 跳浏览器，不进详情
    feeds: ClassVar[list[str]] = ["main"]
    feed_labels: ClassVar[dict[str, str]] = {"main": "主"}
    opened: ClassVar[list[str]] = []

    async def open_feed(self, name: str) -> FeedLoader:
        # KINDS 是 (kind, 序号)
        return StaticFeedLoader([doc_item(self.source_id, i, kind) for kind, i in self.KINDS])

    async def open_detail(self, item: FeedItem) -> DetailLoader:
        type(self).opened.append(f"{self.source_id}:{item.id}")
        return StaticDetailLoader(DetailDoc(title=f"{self.source_id}:{item.id}"))


class SourceA(DocSource):
    source_id = "ka"
    label = "源甲"
    KINDS = [("", 0), ("video", 1), ("", 2), ("", 3)]
    opened: ClassVar[list[str]] = []


class SourceB(DocSource):
    source_id = "kb"
    label = "源乙"
    KINDS = [("", 0), ("", 1)]
    opened: ClassVar[list[str]] = []
