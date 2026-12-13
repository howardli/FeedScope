"""X 取数层：通道页签（知乎/Reddit 同款）——常驻 x.com 页签的页面 fetch 直调 GraphQL。

请求由真 Chrome 发出（取数原语见 core/browser.ChannelTab.fetch）：TLS/头序/
cookie 与登录会话完全自洽，cf_clearance 与 Chrome TLS 绑定的封锁（搜索端点
已兑现过）对页内 fetch 天然不存在——手动只补浏览器不会自动带的头：公开
网页端 Bearer（多年稳定的公开常量）+ X 系声明头；csrf 由统一原语的
cookie_headers 把 ct0 页内就地提升为 X-Csrf-Token（与 SPA 同一动作）。

请求形状（queryId/variables/features）以种子常量起步（快照，零收割成本
零启动延迟），失效自动收割自愈（x_probe.py 的人工收割内建为自动）——
重开页签加载当前部署，收集它加载过的全部 JS chunk（resource entries 为主：
运行时动态加载的 chunk 只有那里可见）下载 grep queryId/operationName 对；
chunk 文件名自带端点名，按名优先下，通常一两个就命中。（2026-11 实测：
X 把自己的 GraphQL 请求从 resource timing 里隐藏了，「抄 SPA 发过的请求
URL」这条路被刻意封死，chunk 才是 qid 的家；页内下载 chunk 有 CORS 墙，
abs.twimg.com 对 httpx 无门禁。）请求报错（errors / 400/404/422，即形状
腐烂）时强制重割，形状确实换过才原参重试一次（Reddit 版本头的同款自愈
闭环）——X 改版换 queryId 从「跑脚本手抄常量」变成「当天自动恢复」；
重割也没换形状才报人话指引。

TweetDetail 的 features chunk 里 grep 不出（features 是调用时拼的，决定
响应形状，Grok 译文字段就在其中）：用种子常量；失效时懒深度截获一次——
瞬态页打开稳定推文（jack/status/20），网络层（page.on("request")）收
浏览器自己发的完整请求 URL——resource timing 隐不掉网络层——收割
qid+variables+features 后关页重试（focalTweetId/cursor 是每次调用的参数，
收割时剔除防锁死）。

401 语义唯一（auth_token 被服务端吊销，cookie 只是还躺在本地）：清失效
cookie（不清的话判登会一直被骗过）+ LoginRequired 走登录引导；403 是
风控/账号受限，重登救不了，提示里说清。搜索不做：SearchTimeline 双重
门禁——x-client-transaction-id（只有 X 自己的 JS 会算）+ cf_clearance
TLS 绑定，页内手动 fetch 同样进不去；「导航+网络层截获」原型验证过可
行但行为耦合重，为低频功能不值当——后人想恢复先读这段。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from feedscope.core import http
from feedscope.core.browser import (
    PAGE_TIMEOUT_MS,
    ChannelTab,
    drop_profile_cookies,
    get_session,
    run_page,
)
from feedscope.core.errors import LoginRequired, SourceError
from feedscope.core.i18n import t
from feedscope.core.loaders import DetailLoader, FeedLoader, dedup_append
from feedscope.core.models import Answer, FeedItem
from feedscope.sources.x.parse import (
    BASE,
    parse_detail_doc,
    parse_detail_entries_and_cursor,
    parse_entries_and_cursor,
    parse_focal_and_replies,
    parse_ordered_results,
    parse_reply,
    parse_tweet,
    parse_tweet_results,
)

_tab = ChannelTab(f"{BASE}/home", name="x")  # 停靠 x.com/home：同源 fetch 与 cookie 的前提

logger = logging.getLogger(__name__)

# 公开网页端 Bearer（多年稳定的公开常量）；浏览器不会自动带，页内手动补
_BEARER = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

# feed -> GraphQL operationName（For You 与 Following 是同族端点：同容器同变量集）
_TIMELINE_OPS: dict[str, str] = {"foryou": "HomeTimeline", "following": "HomeLatestTimeline"}
_DETAIL_OP = "TweetDetail"

# 深度截获用的稳定推文（jack 首推，多年存在）：打开它的详情页即触发 SPA 发 TweetDetail
_STABLE_TWEET = "https://x.com/jack/status/20"

# 每次调用按需拼接、绝不入缓存的变量（收割时剔除：烤进去会把所有详情锁死到截获推文）
_PER_CALL_VARS = ("cursor", "focalTweetId")

# 形状腐烂的状态码（queryId/变量集失效的典型信号）；401/403 是登录/风控语义、
# 429/5xx 是限流/抖动，都不该触发重割
_SHAPE_ROT = frozenset({400, 404, 422})


@dataclass
class _Op:
    """一个 GraphQL 端点的请求形状（收割或种子的最新成果）。"""

    qid: str
    variables: dict[str, Any]
    features: dict[str, Any] | None = None


# 种子（2026-11 抓包快照）：两条收割路都断时的保底，失效自愈会先走收割。
# 时间线必填变量集（缺一个都 422「must be defined」）；翻页由调用方加 cursor
_SEEDS: dict[str, _Op] = {
    "HomeTimeline": _Op(
        qid="fedFLLzmiCAuzPgA8lyh8Q",
        variables={
            "count": 20,
            "includePromotedContent": True,
            "latestControlAvailable": True,
            "requestContext": "launch",
            "withDownvotePerspectives": False,
            "withBirdwatchNotes": False,
            "withCommunity": True,
            "withQuickPromoteEligibilityTweetFields": False,
            "withSuperFollowsUserFields": True,
            "withReactionsMetadata": False,
            "withReactionsPerspectives": False,
            "withSuperFollowsTweetFields": True,
            "withVoice": True,
            "withArticleRichContent": False,
        },
    ),
    "HomeLatestTimeline": _Op(
        qid="BKB7oi212Fi7kQtCBGE4zA",  # 同族端点：直收对方必填集即 200（2026-11 实测）
        variables={},  # 与 HomeTimeline 同变量集，运行时共用（见 _seed_for）
    ),
    "TweetDetail": _Op(
        qid="qpemjmVMoTWDvcRT43JIVQ",
        variables={
            "with_rux_injections": False,
            "rankingMode": "Relevance",
            "includePromotedContent": True,
            "withCommunity": True,
            "withQuickPromoteEligibilityTweetFields": True,
            "withBirdwatchNotes": True,
            "withVoice": True,
        },
        # features 决定响应形状（Grok 译文字段靠其中的 grok_show_grok_translated_post
        # 开关），chunk 里 grep 不出、只有真实请求截获才拿得到
        features={
            "rweb_video_screen_enabled": False,
            "rweb_cashtags_enabled": True,
            "profile_label_improvements_pcf_label_in_post_enabled": True,
            "responsive_web_profile_redirect_enabled": True,
            "rweb_tipjar_consumption_enabled": False,
            "verified_phone_label_enabled": False,
            "creator_subscriptions_tweet_preview_api_enabled": True,
            "responsive_web_graphql_timeline_navigation_enabled": True,
            "premium_content_api_read_enabled": False,
            "communities_web_enable_tweet_community_results_fetch": True,
            "c9s_tweet_anatomy_moderator_badge_enabled": True,
            "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
            "responsive_web_grok_analyze_post_followups_enabled": True,
            "rweb_cashtags_composer_attachment_enabled": True,
            "responsive_web_jetfuel_frame": True,
            "rweb_sports_post_context_enabled": True,
            "x_elections_post_context_enabled": True,
            "responsive_web_grok_share_attachment_enabled": True,
            "responsive_web_grok_annotations_enabled": True,
            "articles_preview_enabled": True,
            "responsive_web_edit_tweet_api_enabled": True,
            "rweb_conversational_replies_downvote_enabled": False,
            "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
            "view_counts_everywhere_api_enabled": True,
            "longform_notetweets_consumption_enabled": True,
            "responsive_web_twitter_article_tweet_consumption_enabled": True,
            "content_disclosure_indicator_enabled": True,
            "content_disclosure_ai_generated_indicator_enabled": True,
            "responsive_web_grok_show_grok_translated_post": True,
            "responsive_web_grok_analysis_button_from_backend": True,
            "post_ctas_fetch_enabled": False,
            "freedom_of_speech_not_reach_fetch_enabled": True,
            "standardized_nudges_misinfo": True,
            "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
            "longform_notetweets_rich_text_read_enabled": True,
            "longform_notetweets_inline_media_enabled": False,
            "responsive_web_nested_quote_preview_enabled": True,
            "responsive_web_grok_image_annotation_enabled": True,
            "responsive_web_grok_imagine_annotation_enabled": True,
            "responsive_web_made_on_x_label_enabled": False,
            "responsive_web_grok_community_note_auto_translation_is_enabled": True,
            "responsive_web_enhance_cards_enabled": False,
        },
    ),
}

_harvest: dict[str, _Op] = {}  # operationName -> _Op（收割成果，覆盖同源种子）

_HARVEST_WAIT = 1.0  # 重开页签后等数据 chunk 挂进 resource entries 的时长（测试置 0）


# ---- 页签里执行的 JS（收集 chunk URL；取数走 ChannelTab.fetch 统一原语）----

# GraphQL 的手动头：Bearer（公开常量）+ X 系声明头；csrf 走 cookie_headers
# 把 ct0 页内就地提升为 X-Csrf-Token（永远新鲜，X 自己的 SPA 同一动作）
_GQL_HEADERS: dict[str, str] = {
    "Authorization": f"Bearer {_BEARER}",
    "X-Twitter-Active-User": "yes",
    "X-Twitter-Client-Language": "zh-cn",
    "X-Twitter-Auth-Type": "OAuth2Session",
}
_CSRF_FROM_COOKIE = {"X-Csrf-Token": "ct0"}

# 当前部署加载过的 JS chunk URL 三路并集：resource entries（运行时动态
# 加载的 chunk 只有这里可见——2026-11 实测 X 把自己的 GraphQL 请求从
# resource timing 里隐藏了、但 JS chunk 照记）+ 页面 HTML 文本（x_probe 的
# 老路）+ script 标签。chunk 里是 queryId 的家，Python 侧下载 grep
_SCRIPT_URLS_JS = """
() => {
  const res = performance.getEntriesByType("resource").map(e => e.name);
  const inHtml = document.documentElement.outerHTML
      .match(/https:\\/\\/abs\\.twimg\\.com\\/[^"'\\s]+\\.js/g) || [];
  const tags = [...document.querySelectorAll("script[src]")].map(s => s.src);
  return [...new Set([...res, ...inHtml, ...tags])].filter(u => u.endsWith(".js"));
}
"""


def _parse_graphql_url(url: str) -> tuple[str, _Op] | None:
    """截获到的 GraphQL URL -> (operationName, 请求形状)；残缺/非目标形状返回 None。

    variables/features 从查询参数还原；每次调用的参数（cursor/focalTweetId）
    剔除——它们由调用方按次拼接，烤进缓存会把翻页/详情锁死到截获那次。
    （深度截获专用：resource timing 隐 API 请求，SPA 发过的 URL 拿不到了。）
    """
    parts = urllib.parse.urlsplit(url)
    m = re.search(r"/i/api/graphql/([^/]+)/([^/?]+)$", parts.path)
    if not m:
        return None
    qs = urllib.parse.parse_qs(parts.query)

    def _json_param(key: str) -> dict[str, Any]:
        try:
            data = json.loads(qs.get(key, ["{}"])[0])
            return (
                {k: v for k, v in data.items() if k not in _PER_CALL_VARS}
                if isinstance(data, dict)
                else {}
            )
        except ValueError:
            return {}

    return m.group(2), _Op(
        qid=m.group(1), variables=_json_param("variables"), features=_json_param("features") or None
    )


async def _download_chunk(url: str) -> str | None:
    """下载一个公开 CDN chunk（abs.twimg.com 无门禁，httpx 即可）；失败返回 None。

    敌意源里的公开请求走 httpx（边界按请求定不按源定）；sample=False——
    JS bundle 不是 API 响应，落样本只占地方。"""
    try:
        r = await http.get(url, source="X chunk", sample=False)
    except SourceError:
        return None
    return r.text


_QID_RE = re.compile(r'queryId:"([^"]+)",operationName:"([^"]+)"')


def _seed_for(op_name: str) -> _Op | None:
    """种子里取形状（收割缺这个端点时兜底）。"""
    op = _SEEDS.get(op_name)
    if op is None:
        return None
    if not op.variables and op_name == "HomeLatestTimeline":
        return _Op(
            qid=op.qid, variables=dict(_SEEDS["HomeTimeline"].variables)
        )  # 同族端点共用变量集
    return op


async def harvest() -> None:
    """重新收割时间线请求形状（失效自愈 / x_probe 巡检用）。

    先重开页签（停靠的 SPA 可能还是旧部署），等数据 chunk 挂进 resource
    entries，再收集当前部署的全部 chunk 下载 grep queryId/operationName 对。
    chunk 文件名自带端点名（如 shared~bundle.Compose~bundle.HomeTimeline~）：
    名字带缺口端点的优先下，通常一两个 chunk 就命中；只补缺口端点（收割
    成果不被只带 qid 的 grep 反复覆盖），variables 沿用已有形状。失败静默
    ——种子还在，取数不受阻。TweetDetail 不进 grep：种子 + 懒深度截获
    （_deep_capture_detail）已覆盖。
    """
    await _tab.reset()  # 重开页签：旧页签真关掉（每次自愈漏一只 x.com 页签的话，会话越长占得越多）
    try:
        await _tab.get()  # 重开页签（goto 完成），收割才算数
    except Exception:
        # 页签打不开等硬错误：交给种子兜底（自愈路径记 debug，抓不到不打扰人）
        logger.debug("queryId 收割：页签重开失败", exc_info=True)
        return
    await asyncio.sleep(_HARVEST_WAIT)  # SPA 数据 chunk 异步加载，稍等它进 resource entries
    try:
        chunks = await _tab.eval(_SCRIPT_URLS_JS) or []
    except Exception:
        logger.debug("queryId 收割：读 resource entries 失败", exc_info=True)
        return
    missing = [op for op in _TIMELINE_OPS.values() if op not in _harvest]
    chunks = sorted(
        set(chunks),
        key=lambda u: (0 if any(op.lower() in u.lower() for op in missing) else 1, u),
    )
    for u in chunks:
        if "twimg.com" not in u or not u.endswith(".js"):
            continue
        text = await _download_chunk(u)
        if not text:
            continue
        for m in _QID_RE.finditer(text):
            op_name = m.group(2)
            if op_name not in missing:
                continue
            seed = _seed_for(op_name)
            if seed is not None:
                _harvest[op_name] = _Op(
                    qid=m.group(1), variables=dict(seed.variables), features=seed.features
                )
                missing.remove(op_name)
        if not missing:
            return


def _resolve(op_name: str) -> _Op | None:
    """当前生效的形状：收割优先、种子兜底。"""
    return _harvest.get(op_name) or _seed_for(op_name)


def shape_report() -> dict[str, dict[str, Any] | None]:
    """三个端点当前生效的请求形状摘要（诊断用：scripts/x_probe.py 打印现场）。

    每项 = {qid, src（harvest 收割 / seed 种子）, variables（变量名）, features（数量）}；
    两路都没有为 None。只给形状不给值——输出不含 cookie、变量值与响应体。
    """
    report: dict[str, dict[str, Any] | None] = {}
    for op_name in ("HomeTimeline", "HomeLatestTimeline", _DETAIL_OP):
        op = _resolve(op_name)
        report[op_name] = (
            None
            if op is None
            else {
                "qid": op.qid,
                "src": "harvest" if op_name in _harvest else "seed",
                "variables": sorted(op.variables),
                "features": len(op.features or {}),
            }
        )
    return report


async def _deep_capture_detail() -> _Op | None:
    """懒深度截获 TweetDetail 形状：瞬态页开稳定推文，网络层收 SPA 自己发的请求。

    features 只有这条路拿得到（chunk grep 不出）；页面用完即关（run_page），
    不碰常驻通道页签。截不到（推文没了/改版没了这个端点）返回 None。
    """
    box: dict[str, str] = {}

    def on_request(req: Any) -> None:
        if "/i/api/graphql/" in req.url and req.url.split("?")[0].endswith(f"/{_DETAIL_OP}"):
            box["url"] = req.url

    async def _watch(page: Any) -> None:
        page.on("request", on_request)
        await page.goto(_STABLE_TWEET, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        for _ in range(30):  # 最多等 15 秒（渲染期请求，等它出现）
            if box:
                return
            await page.wait_for_timeout(500)

    try:
        await get_session().run(run_page, _watch)
    except Exception:
        # 瞬态页打不开/超时：回落到 harvest + 种子，不让自愈路径裸炸
        logger.debug("TweetDetail 深度截获失败（回落种子）", exc_info=True)
        return None
    if not box or not (parsed := _parse_graphql_url(box["url"])):
        return None
    _harvest[_DETAIL_OP] = parsed[1]
    return parsed[1]


async def _raw(url: str, *, source: str) -> tuple[int | None, dict[str, Any], float | None]:
    """一次页签 fetch -> (状态码或 None, body, Retry-After 秒数或 None)；
    解包/报错/样本落盘见 ChannelTab.fetch。"""
    status, body, retry_after = await _tab.fetch(
        url, source=source, headers=_GQL_HEADERS, cookie_headers=_CSRF_FROM_COOKIE
    )
    # 登录墙 HTML / 代理错误页（不是 GraphQL JSON）由 ChannelTab.fetch 统一报
    return status, (body or {}), retry_after


def _url(op_name: str, op: _Op, extra_vars: dict[str, Any] | None) -> str:
    """operationName + 形状 + 按次变量（cursor/focalTweetId）-> 完整 GraphQL URL。"""
    variables = dict(op.variables, **(extra_vars or {}))
    params = {"variables": json.dumps(variables)}
    if op.features:
        params["features"] = json.dumps(op.features)
    return f"{BASE}/i/api/graphql/{op.qid}/{op_name}?{urllib.parse.urlencode(params)}"


async def _heal_shape(op_name: str, stale: _Op) -> _Op | None:
    """形状腐烂后的重割：TweetDetail 走懒深度截获（features 只有这条路拿得到），
    时间线端点作废旧条目后重 grep chunk——收割只补缺口（missing = not in
    _harvest），不先作废就会话中途轮换的 queryId 永远重割不到。形状确实换过
    才返回新形状（没换 = 真改版坏了，None 让调用方收口成人话指引）。"""
    _harvest.pop(op_name, None)
    healed = await _deep_capture_detail() if op_name == _DETAIL_OP else None
    if healed is None:
        await harvest()
        healed = _resolve(op_name)
    return None if healed is None or healed == stale else healed


async def _graphql(
    op_name: str, extra_vars: dict[str, Any] | None, *, source: str
) -> dict[str, Any]:
    """一次 GraphQL 调用 -> body；登录/风控语义转译，形状腐烂自动重割自愈一次。"""
    op = _resolve(op_name)
    if op is None:
        await harvest()
        op = _resolve(op_name)
        if op is None:
            raise SourceError(t("errors.x_no_shape", source=source))
    for attempt in range(2):
        url = _url(op_name, op, extra_vars)
        status, body, retry_after = await _raw(url, source=source)
        if (
            status == 401
        ):  # auth_token 被服务端吊销：清失效 cookie（判登 cookie 在即算已登录会一直被骗）再引导重登
            await drop_profile_cookies("https://x.com", ("auth_token", "ct0"))
            raise LoginRequired(t("errors.x_login_expired")) from None
        if status == 403:
            raise SourceError(t("errors.x_403", source=source)) from None
        if status and status not in _SHAPE_ROT:
            raise SourceError(
                t("errors.x_status_retry", source=source, status=status),
                status=status,
                retry_after=retry_after,  # 429 带 Retry-After：限流冷却的时长以它为准
            ) from None
        if not status and (not body.get("errors") or body.get("data")):
            # 没有 errors，或者 errors 之外还带着 data：后者是部分失败（个别条目取
            # 不到 / 超时之类），时间线本体是好的——照常交给解析层取其所有。形状
            # 腐烂（queryId 失效）的形态是只有 errors：把它也算进去的话，每次部分
            # 失败都要重开页签重割一遍，割不出新形状再把到手的数据整批丢掉
            return body
        if attempt == 0:  # 形状腐烂（errors/400/404/422）：重割出的新形状原参重试一次
            healed = await _heal_shape(op_name, op)
            if healed is None:
                break  # 重割也没换形状：不空转重试，人话指引收口
            op = healed
    raise SourceError(t("errors.x_shape_stale", source=source))


async def fetch_entries(feed: str, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    """时间线一次 GraphQL 调用 -> (entries, 下一页 cursor)；feed 见 _TIMELINE_OPS。"""
    op_name = _TIMELINE_OPS[feed]
    data = await _graphql(
        op_name, {"cursor": cursor} if cursor else None, source=t("sources.x.timeline")
    )
    return parse_entries_and_cursor(data)


async def fetch_conversation(
    rest_id: str, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """推文会话一次 GraphQL 调用 -> (entries, 回复翻页 cursor)。"""
    extra = {"focalTweetId": rest_id}
    if cursor:
        extra["cursor"] = cursor
    data = await _graphql(_DETAIL_OP, extra, source=t("sources.x.detail"))
    return parse_detail_entries_and_cursor(data)


class XFeedLoader(FeedLoader):
    """主页时间线（推荐/正在关注）：游标翻页 + 按推文 id 去重；不持有页签。

    done 在响应里没有 cursor-bottom 时为真（无限流通常永远有下一页，拉空只是抖动）。
    """

    def __init__(self, feed: str) -> None:
        self.items: list[FeedItem] = []
        self._seen: set[str] = set()
        self._cursor: str | None = None  # None = 首页
        self._feed = feed
        self._done = False

    @property
    def done(self) -> bool:
        return self._done

    async def load_more(self) -> list[FeedItem]:
        if self._done:
            return []
        entries, cursor = await fetch_entries(self._feed, self._cursor)
        self._cursor = cursor
        self._done = cursor is None
        return dedup_append(
            self.items, self._seen, (parse_tweet(r) for r in parse_tweet_results(entries))
        )


class XTweetDetailLoader(DetailLoader):
    """推文详情：焦点推文首批给出，回复沿 ShowMore cursor 翻页，按推文 id 去重。

    TweetDetail 的 cursor 无回复也一直发（0 回复推文也带游标），故「空页/无回复」
    直接判 done，否则 n 会无休空转。不持有页签（通道进程级共享）。
    """

    def __init__(self, rest_id: str, entries: list[dict[str, Any]], cursor: str | None) -> None:
        self._rest_id = rest_id
        self._cursor = cursor
        self._seen: set[str] = set()  # 已输出的推文 id（焦点 + 父推 + 回复，跨页去重）
        focal, parent, replies = parse_focal_and_replies(entries, rest_id)
        if not focal:
            raise SourceError(t("errors.x_detail_empty"))
        self.doc = parse_detail_doc(focal, parent)
        self._seen.add(str(focal.get("rest_id") or ""))
        if parent:
            self._seen.add(str(parent.get("rest_id") or ""))
        if not self._answers(replies):
            self._cursor = None  # 首批即无回复：会话确无回复，无谓的游标不再翻

    def _answers(self, results: list[dict[str, Any]]) -> list[Answer]:
        """推文 result 列表 -> Answer 批次（残卡丢弃），写入 doc。

        本批去重登记（rest_id -> self._seen）在此完成：首批经 __init__ 与
        翻页经 load_more 同走这里，残卡也登记（空 id 除外，与 dedup_by 同
        语义）——conversationthread 重复交付的回复不会再吐成重复楼层。"""
        for r in results:
            if rid := str(r.get("rest_id") or ""):
                self._seen.add(rid)
        new = [a for a in map(parse_reply, results) if a is not None]
        self.doc.answers.extend(new)
        return new

    @property
    def done(self) -> bool:
        return self._cursor is None

    async def load_more(self) -> list[Answer]:
        if self._cursor is None:
            return []
        entries, cursor = await fetch_conversation(self._rest_id, self._cursor)
        self._cursor = cursor
        new = self._answers(parse_ordered_results(entries, self._seen))
        if not new:
            self._cursor = None  # 空页 = 真到头（游标会一直发，空页判死避免空转）
        return new
