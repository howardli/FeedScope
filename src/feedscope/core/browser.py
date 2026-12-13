"""BrowserSession：本机 Chrome + 持久 profile 的唯一入口。

约定：
- 全 app 单例、惰性启动（首次用到才拉起浏览器）
- 所有页面操作走 run()，持锁串行执行 -> 无并发竞争
- profile 是独立目录，绝不碰用户日常 Chrome 的默认 profile
- App 退出时 close_session() 兜底清理

本机 Chrome 的发现（find_chrome）、公共启动参数（chrome_launch_kwargs）与页面
导航超时（PAGE_TIMEOUT_MS）也归这里：browser.py（TUI 内无头）、services/login
（手动登录有头）、X 的瞬态页、doctor 自检共用同一份，别处不再各抄。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar

from platformdirs import user_cache_path

from feedscope.core import samples
from feedscope.core.errors import SourceError
from feedscope.core.http import retry_after_value
from feedscope.core.i18n import t
from feedscope.core.jsonio import dump_atomic

logger = logging.getLogger(__name__)

PROFILE_DIR = user_cache_path("feedscope") / "chromium-profile"

# Playwright 页面导航超时（毫秒）
PAGE_TIMEOUT_MS = 30_000

# channel="chrome" 硬编码依赖的标准安装位置（macOS）与 PATH 候选名（Linux）
CHROME_PATH = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
CHROME_BINS = ("google-chrome", "google-chrome-stable", "chrome", "google-chrome-beta")


def find_chrome() -> str:
    """Chrome 可执行文件路径；找不到回空串（doctor 自检与截图脚本共用的唯一实现）。"""
    if CHROME_PATH.exists():
        return str(CHROME_PATH)
    return next((p for name in CHROME_BINS if (p := shutil.which(name))), "")


def chrome_launch_kwargs() -> dict[str, Any]:
    """Chrome persistent context 公共启动参数（channel 固定本机 Chrome，无开关）。

    TUI 内无头取数（本模块）与有头手动登录（services/login）共用；headless
    由调用方给。
    """
    return {
        "channel": "chrome",
        "viewport": {"width": 1280, "height": 900},  # 桌面布局，避免命中移动端 DOM
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "args": ["--disable-blink-features=AutomationControlled"],
    }


class ProfileInUse(SourceError):
    """浏览器 profile 正被另一个活着的进程使用（Chrome 的 SingletonLock 属于它）。"""


def _lock_owner_pid(lock: Path) -> int | None:
    """SingletonLock 属于的本机活进程的 pid；不是这种情形回 None。

    锁是指向「主机名-pid」的符号链接（Chromium ProcessSingleton 的约定）。
    主机名对不上（profile 是从别的机器拷来的）、解析不出 pid、进程已不在，
    都谈不上「有人在用」。"""
    try:
        target = os.readlink(lock)
    except OSError:
        return None  # 不是符号链接 / 读不了：无从判断，按残留处理
    host, sep, pid = target.rpartition("-")
    if not sep or not pid.isdigit() or host != socket.gethostname():
        return None
    try:
        os.kill(int(pid), 0)  # 只探测存在性，不发信号
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # 别的用户的进程：活着，只是无权给它发信号
    except OSError:
        return None
    return int(pid)


def drop_stale_locks() -> None:
    """异常退出残留的 Singleton* 锁会让 Chrome 拒绝启动，启动前清掉。

    「残留」要真判断：锁属于一个还活着的进程 = 另一个 feedscope（另一个终端的
    TUI / feedscope login / probe）正在用这个 profile——它的锁不能删，删了随后
    就是两个 Chrome 共用一个 profile（登录态互相覆盖、数据库损坏）。这种情况
    抛 ProfileInUse，启动失败并把 pid 说清楚。"""
    owner = _lock_owner_pid(PROFILE_DIR / "SingletonLock")
    if owner is not None:
        raise ProfileInUse(t("errors.profile_in_use", pid=owner))
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        lock = PROFILE_DIR / name
        try:
            if lock.is_symlink() or lock.exists():
                lock.unlink()
        except OSError:
            logger.warning("无法清理残留锁 %s", lock)


_T = TypeVar("_T")

_HEADLESS_UA_RE = re.compile(r"HeadlessChrome/[\d.]+")


async def run_page(context: Any, op: Callable[[Any], Awaitable[_T]]) -> _T:
    """开新页执行 op(page) 并保证页签关闭（成功、异常、被取消都关）；页不跨调用存活。

    适用于「开页 → 取数 → 关页」的瞬态操作（X 详情的懒深度截获）。
    需要跨调用活着的页签不要用它：常驻通道页签由 ChannelTab 自管（eval
    弃页即 close_page），Loader 持有的活页签由其 close() 负责。
    """
    page = await context.new_page()
    try:
        return await op(page)
    finally:
        with suppress(Exception):
            await page.close()


async def close_page(page: Any) -> None:
    """关闭 Loader 持有的页签：幂等，出错自己吞（与 Loader.close 同约定）。"""
    try:
        if not page.is_closed():
            await page.close()
    except Exception:
        pass


class ChannelTab:
    """常驻取数通道页签：停靠某 URL 的进程级单例 + evaluate 自愈 + 页内 fetch 原语。

    敌意源（知乎/Reddit/X）共用的取数通道形态——请求由真 Chrome 的页面
    fetch 发出，TLS/头序/cookie 与登录会话完全自洽。生命周期全在这里：
    单例复用、页签被关重建、evaluate 撞上在途跳转（context destroyed）
    换页签重试一次。页签随 BrowserSession 生灭，无需显式释放。

    各源差异走四个显式扩展点，不往本类里加源名分支：
    - check：开页校验钩子（知乎的登录墙）；其 LoginRequired 原样穿透
      fetch 的通用异常包装（否则登录引导语义在取数原语层就被吞掉）
    - fetch() 的 headers / cookie_headers / referrer / as_text：每次请求的
      头形状与正文形态（Reddit 的 Accept+版本头、X 的 Bearer+ct0 csrf、
      知乎的 x-zse-93 与 referer）
    - eval()：任意复合脚本的逃生口（知乎的开题并行拉取/子回复补全——
      多请求一 evaluate 的形态单次 fetch 表达不了）
    - 登录/自愈语义（401/403 转译、版本头与 queryId 的收割重试）留在
      各源 fetch 层：策略各站不同，统一反而互相缠绕
    """

    def __init__(
        self,
        park_url: str,
        *,
        check: Callable[[Any], Awaitable[None]] | None = None,
        name: str = "",
    ) -> None:
        self._park_url = park_url
        self._check = check  # 开页后校验（登录墙等）：抛即弃页原样上交
        self._name = name or park_url  # 定位标签（日志/排错）
        self._page: Any = None

    async def get(self) -> Any:
        """取（必要时开）通道页签；页签被关后下一次取重新开。"""
        if self._page is not None and not self._page.is_closed():
            return self._page

        async def _open(ctx: Any) -> Any:
            # 双检：get() 的检查与开页不在同一临界区——两个并发取数（刷新与
            # 开详情）都观察到页签失效时会把 _open 排进 session 锁两次，各自
            # 开页、后开的覆写 _page、先开的就此泄漏成孤儿页。锁内再看一眼，
            # 有人开好了就复用它的。
            if self._page is not None and not self._page.is_closed():
                return self._page
            page = await ctx.new_page()
            try:
                await page.goto(
                    self._park_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS
                )
                if self._check is not None:
                    await self._check(page)
            except BaseException:
                await close_page(page)
                raise
            return page

        self._page = await get_session().run(_open)
        return self._page

    async def eval(self, script: str, arg: Any = None) -> Any:
        """页签里 evaluate；页签废了（在途跳转/被关）换新页签重试一次。

        页面 fetch 自身的失败不走这层（JS 里按约定回 __status/__error，
        不抛异常穿过 evaluate），只有 Playwright 层的页签失效才重建。
        """
        for attempt in range(2):
            page = await self.get()
            try:
                return await page.evaluate(script, arg)
            except Exception:
                # 还是自己那只才弃：evaluate 不在会话锁里，并发的另一个调用可能已经
                # 重开并换上了新页签——无条件置 None 会把那只活的丢成孤儿页
                if self._page is page:
                    await self.reset()  # 弃掉的页签要真关掉（孤儿页占内存，见 reset）
                else:
                    await close_page(page)
                if attempt:
                    raise

    async def fetch(
        self,
        url: str,
        *,
        source: str,
        headers: dict[str, str] | None = None,
        cookie_headers: dict[str, str] | None = None,
        referrer: str | None = None,
        as_text: bool = False,
    ) -> tuple[int | None, Any, float | None]:
        """页签里发一次 fetch -> (HTTP 状态码或 None, 正文, Retry-After 秒数或 None)；
        网络/结构失败转 SourceError。

        统一的页内取数原语（知乎/Reddit/X 共用，返回约定 __status/__error/
        __body 见 _FETCH_JS）：UA/头序/cookie/TLS 全是真 Chrome 的，调用方只
        补浏览器不会自动带的东西——headers 手动头；cookie_headers「cookie 值
        提升为头」的映射（如 X 的 ct0 -> X-Csrf-Token，页内就地读、永远新鲜，
        与 SPA 自己同一动作）；referrer 指定则覆盖页签自然 referer；as_text
        拿 HTML 文本（Reddit）否则按 JSON 解析（知乎/X），此时顶层不是 JSON
        对象（登录墙 HTML / 代理错误页）也在这里一并报「结构异常」。成功且
        拿到正文时顺手落样本（samples 未开启零开销，probe 改版修复流水线
        三源同权）。状态码原样上交，401/403 的语义转译归各源；非 2xx 响应带
        Retry-After 的话一并带回（秒数，同源响应才读得到这个头）——源在抛 429 的
        SourceError 时把它填进 retry_after，限流冷却的时长以它为准（与 core/http
        同一条约定，见 core.errors.SourceError）。
        """
        try:
            data = await self.eval(
                _FETCH_JS, [url, headers or {}, cookie_headers or {}, referrer, as_text]
            )
        except SourceError:
            # 已是面向用户的文案，原样穿透，不被通用包装再套一层「请求失败：」——
            # 开页校验钩子（check，如知乎登录墙）抛的 LoginRequired 语义优先，
            # 否则源的登录引导全被吞掉；会话启动撞上的 ProfileInUse 同理
            raise
        except Exception as exc:  # Playwright 层失败（重建重试也没救回来）
            raise SourceError(t("errors.http_failed", source=source, error=exc)) from exc
        if not isinstance(data, dict):
            raise SourceError(t("errors.bad_structure_short", source=source))
        if err := data.get("__error"):
            if err == _TIMEOUT_MARK:
                raise SourceError(
                    t(
                        "errors.http_timeout",
                        source=source,
                        seconds=_FETCH_TIMEOUT_MS // 1000,
                        url=url,
                    )
                ) from None
            raise SourceError(t("errors.http_failed", source=source, error=err))
        status = data.get("__status")
        body = data.get("__body")
        if status is None and body is None:
            raise SourceError(t("errors.bad_structure_short", source=source))
        if not as_text and body is not None and not isinstance(body, dict):
            raise SourceError(t("errors.bad_structure_not_object", source=source))
        status_i = int(status) if status else None
        retry_after = retry_after_value(data.get("__retry_after")) if status_i else None
        if status_i is None and body is not None:
            # 样本名用通道名（ascii：zhihu/reddit/x），source 只管错误文案——
            # 纯中文标签过 url_name 会被清成 src，样本就没主了
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            samples.save(samples.url_name(self._name, url), text)
        return status_i, body, retry_after

    async def reset(self) -> None:
        """弃单例（下一次 get 重开）；出错自愈路径用。

        弃掉的页签真关掉：只置 None 会让它在 context 里留成孤儿页——自愈一次多
        一只整页的 SPA（浏览器会话关闭前一直占内存）。先摘引用再关：关页要等，
        这期间并发的 get() 该去开新页，不该再把要关的这只发出去。"""
        page, self._page = self._page, None
        if page is not None:
            await close_page(page)


# 页内 fetch 的超时（毫秒），与页面导航超时同值。fetch 自身不超时、
# page.evaluate 也不超时：网络挂起时协程会无限等待，并一直持有 BrowserSession
# 的锁——判登与其它源的取数全部排队。到点 AbortSignal 以 TimeoutError 中止，
# JS 按约定回 _TIMEOUT_MARK，Python 侧转成与 httpx 同款的超时文案
_FETCH_TIMEOUT_MS = 30_000
_TIMEOUT_MARK = "__timeout__"

# 页签里执行的统一 fetch：失败按约定回 __status（非 2xx，带 Retry-After 就一起带
# __retry_after——同源响应才读得到）、__error（网络或解析异常），成功回 __body
# （文本或 JSON）。cookie_headers 把指定 cookie 的值就地提升为请求头（页内读永远
# 新鲜）；不抛 JS 异常穿过 evaluate
_FETCH_JS = """
async ([url, headers, cookieHeaders, referrer, asText]) => {
  try {
    const h = Object.assign({}, headers);
    for (const [name, cookie] of Object.entries(cookieHeaders)) {
      // cookie 名里的正则元字符先转义（名字是调用方给的，不当正则源用）
      const esc = cookie.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&");
      const v = (document.cookie.match(new RegExp("(?:^|;\\\\s*)" + esc + "=([^;]+)")) || [])[1];
      if (v) h[name] = decodeURIComponent(v);
    }
    const opts = {
      headers: h,
      credentials: "include",
      signal: AbortSignal.timeout(__TIMEOUT_MS__),
    };
    if (referrer) opts.referrer = referrer;
    const r = await fetch(url, opts);
    if (!r.ok) {
      const retryAfter = r.headers.get("Retry-After");
      if (retryAfter) return { __status: r.status, __retry_after: retryAfter };
      return { __status: r.status };
    }
    return { __body: asText ? await r.text() : await r.json() };
  } catch (e) {
    return { __error: e.name === "TimeoutError" ? "__TIMEOUT_MARK__" : String(e) };
  }
}
""".replace("__TIMEOUT_MS__", str(_FETCH_TIMEOUT_MS)).replace("__TIMEOUT_MARK__", _TIMEOUT_MARK)


_UA_CACHE_TTL = 7 * 24 * 3600  # Chrome 版本几天到几周才变，探针结果落盘缓存


def _read_ua_cache() -> str | None:
    """读 UA 缓存（含 Chrome 版本探针的完整结果）；过期/缺失/损坏返回 None。"""
    try:
        data = json.loads((PROFILE_DIR.parent / "chrome-ua.json").read_text())
        if (
            isinstance(data, dict)
            and data.get("ua")
            and time.time() - data.get("ts", 0) < _UA_CACHE_TTL
        ):
            return str(data["ua"])  # json.loads 是 Any，str() 收口（get 已守卫其确为串）
    except (OSError, ValueError):
        pass
    return None


def _write_ua_cache(ua: str) -> None:
    """落盘 UA 缓存（写失败不声张：下次再探一次而已）。"""
    try:
        dump_atomic(PROFILE_DIR.parent / "chrome-ua.json", {"ua": ua, "ts": time.time()})
    except OSError:
        logger.warning("UA 缓存写盘失败（不影响本次运行）")


async def _chrome_ua(pw: Any) -> str | None:
    """把无头 UA 修成与本机有头 Chrome 逐字一致（探针浏览器问真实版本）。

    无头 Chrome 的 UA 自带 HeadlessChrome/<major>.0.0.0 标记（小版本被冻结），
    反爬（如 Cloudflare 的托管挑战）见到它就挂死不自解。其余指纹
    （brands/WebGL/webdriver）本就干净，只改 UA 即可全过；用探针浏览器
    拿完整版本号，Chrome 自动升级后 UA 也跟着对。探针失败则返回 None 不覆写，
    别让这条反爬路径挡住其他源。探针要额外拉起一只 Chrome（~1s），结果落盘
    缓存 7 天（见 _read_ua_cache）——常规启动直接命中，不再付这笔钱。
    """
    if cached := _read_ua_cache():
        return cached
    browser = await pw.chromium.launch(channel="chrome", headless=True)
    try:
        page = await browser.new_page()
        headless_ua: str = await page.evaluate("navigator.userAgent")
        version: str = browser.version.removeprefix("Chrome/")  # 关掉前取，如 152.0.7977.65
    finally:
        await browser.close()
    # 整只 HeadlessChrome/<版本> token 换成 Chrome/<完整版本>：冻结形态
    # （major.0.0.0）与完整小版本形态都吃得下，不会静默漏替换
    ua, n = _HEADLESS_UA_RE.subn(lambda _: f"Chrome/{version}", headless_ua)
    if n == 0:
        return None  # 未来 Chrome 不再打 Headless 标记，就无须修
    _write_ua_cache(ua)
    logger.info("headless UA 修正: %s", ua)
    return ua


class BrowserSession:
    """管理一个 Playwright persistent context（channel 固定为本机 Chrome）。"""

    def __init__(self) -> None:
        self._pw: Any = None  # Playwright 句柄
        self._context: Any = None  # BrowserContext
        self._lock = asyncio.Lock()

    @property
    def started(self) -> bool:
        return self._context is not None

    async def start(self) -> None:
        if self._context is not None:
            return
        async with self._lock:
            if self._context is not None:  # double-check：并发 start 只拉起一次
                return
            from playwright.async_api import async_playwright

            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            drop_stale_locks()
            logger.info("launch chrome, profile=%s", PROFILE_DIR)
            self._pw = await async_playwright().start()
            try:
                ua = await _chrome_ua(self._pw)
            except Exception:
                logger.warning("探测 Chrome 版本失败，沿用原生 headless UA", exc_info=True)
                ua = None
            ua_kwargs: dict[str, Any] = {"user_agent": ua} if ua else {}
            self._context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=True,  # TUI 内无头；login 子命令另有有头入口
                **chrome_launch_kwargs(),  # channel/viewport/locale 等，与 login 共用
                **ua_kwargs,
            )

    async def run(self, op: Callable[..., Awaitable[_T]], *args: Any, **kwargs: Any) -> _T:
        """串行执行一次浏览器操作：op(context, *args, **kwargs) -> awaitable，全 app 排队走这里。"""
        await self.start()
        async with self._lock:
            return await op(self._context, *args, **kwargs)

    async def close(self) -> None:
        """直接关闭，不抢锁：退出路径上可能还有持锁的取数任务，不能被它卡死。"""
        context, pw = self._context, self._pw
        self._context = self._pw = None
        if context is not None:
            with suppress(Exception):
                await context.close()
        if pw is not None:
            with suppress(Exception):
                await pw.stop()


_SESSION: BrowserSession | None = None


def get_session() -> BrowserSession:
    global _SESSION
    if _SESSION is None:
        _SESSION = BrowserSession()
    return _SESSION


async def close_session() -> None:
    global _SESSION
    if _SESSION is not None:
        await _SESSION.close()
        _SESSION = None


async def profile_cookies(url: str) -> dict[str, str]:
    """读持久 profile 某域的 cookie（本地操作，不导航、不触发反爬）。

    判登门这类「本地看 cookie」的检查用（X/Reddit 的源声明层）：返回全部
    name->value，判登规则（哪个键在、怎么解码）由调用方自己定，不在这里
    替它做决定。
    """
    cookies = await get_session().run(lambda ctx: ctx.cookies(url))
    return {c["name"]: c["value"] for c in cookies}


async def drop_profile_cookies(url: str, names: tuple[str, ...]) -> None:
    """清掉持久 profile 里指定名字的 cookie（本地操作，与 logout 同一动作）。

    登录态被服务端吊销后 cookie 只是「还躺在本地」——不清掉的话判登
    （cookie 在即算已登录）与账号屏会一直被骗过，用户只能反复撞 401/403。
    源在确认登录态失效后调这里清掉再抛 LoginRequired（X 的 401 自愈路径）。
    url 只为对齐 profile_cookies 的形态：clear_cookies 按名字全域清。
    """

    async def _clear(ctx: Any) -> None:
        for name in names:
            await ctx.clear_cookies(name=name)

    await get_session().run(_clear)
