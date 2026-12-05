"""wnacg 站内抓取与页面解析。

站点在 Cloudflare 后面，抓页有三条硬约束（都来自上游实现的实测结论，照抄即可）：

1. **每分钟 50 次**：超过 60 次/分钟会直接回 429，所以分页请求统一走滑动窗口限速；
2. **必须桌面 UA**：移动 UA 会拿到移动版布局，下面的解析规则全部失效；
3. **游客会 404**：部分图集与「仅登录可见」的分类对未登录访客返回 404，因此 `/photos-` 的
   404 不能一律当成「作品不存在」，要提示「可能需要登录」。

图址页（`-gallery-`）返回的图片地址是**协议相对 URL + 时效签名**：
`//img5.wnimg2.cfd/data/4015/00/001.jpg?verify=<时间戳>-<签名>`。签名随图址下发，
所以拿到图址就要尽快下载，不要缓存复用、也不要去掉 query。
"""

from __future__ import annotations

import asyncio
import html as html_module
import re
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

from astrbot.api import logger

from ....domain import ChannelError, ChannelUnreachable
from ....domain.constants import PLUGIN_NAME
from .constants import (
    PAGE_REQUESTS_PER_MINUTE,
    RANKING_PATH,
    SEARCH_PATH,
    USER_AGENT,
)

if TYPE_CHECKING:  # 仅为类型标注；运行时按下面的惰性分支处理依赖缺失
    import aiohttp
else:
    try:
        import aiohttp
    except ImportError:  # pragma: no cover - AstrBot 运行时自带 aiohttp
        aiohttp = None

# 这几种状态说明请求被 Cloudflare 挡下，而不是「页面不存在」
_CHALLENGE_STATUS = frozenset({403, 429, 503})

# 详情页的 `<h2>` 就是作品标题
_TITLE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.DOTALL | re.IGNORECASE)
# 标签区：`<div class="addtags">標籤：<a class="tagshow" …>`，取其中的 a 文本
_TAGS_BLOCK = re.compile(
    r'class="addtags"[^>]*>(.*?)</div>', re.DOTALL | re.IGNORECASE
)
_TAG_LINK = re.compile(
    r"<a[^>]*class=\"[^\"]*\btagshow\b[^\"]*\"[^>]*>(.*?)</a>",
    re.DOTALL | re.IGNORECASE,
)
# 详情页信息条里的「頁數：194P」，单本相册的图片张数；合辑给的是所有子相册之和
_PAGE_COUNT = re.compile(r"頁數[：:]\s*(\d+)\s*P", re.IGNORECASE)
# 合辑的章节入口：data-chid 是子相册自己的 aid（不是章节序号）
_CHAPTER_LINK = re.compile(
    r"<a[^>]*class=\"[^\"]*\btagshow\b[^\"]*\"[^>]*data-chid=\"(\d+)\"[^>]*>(.*?)</a>",
    re.DOTALL | re.IGNORECASE,
)
# 章节列表自身的翻页：/photos-index-aid-401500-page-2.html
_CHAPTER_PAGE_HREF = re.compile(r"/photos-index-aid-\d+-page-(\d+)\.html")
# 图址：协议相对 URL，可能带 ?verify=<时间戳>-<签名>
_IMAGE_URL = re.compile(
    r"""//[^\s"'\\]+\.(?:jpe?g|png|webp|gif)(?:\?[^\s"'\\]*)?""", re.IGNORECASE
)
_TAG_STRIP = re.compile(r"<[^>]+>")
_WHITESPACE = re.compile(r"\s+")
_FIRST_DIGITS = re.compile(r"\d+")
# 主域名迟迟不回时，最多等这么久就把下一个域名一起打出去（秒）。
# 站点镜像常年「连得上但没响应」，换成下一个域名要等满 request_timeout（默认 30 秒），
# 而一次下载要抓详情页 + 图址页好几页，每一页都白等一遍就是几分钟。并发抢线把它压到个位数。
HEDGE_SECONDS: Final = 8.0

# 用户可能贴站内链接：/photos-index-aid-<aid>[-sid-<sid>].html
_ALBUM_IN_TEXT = re.compile(
    r"/photos-(?:index|slide|list|gallery)(?:-page-\d+)?-aid-(\d+)(?:-sid-(\d+))?"
)


@dataclass(slots=True)
class SearchHit:
    """搜索结果里的一条作品：只留展示与下载入口需要的字段。"""

    comic_id: str
    title: str = ""
    page_count: int = 0
    cover_url: str = ""


@dataclass(slots=True)
class AlbumPage:
    """一次详情页解析的结果。"""

    title: str = ""
    tags: list[str] = field(default_factory=list)
    # 详情页「頁數：194P」里的张数；解析不到时为 0（展示层省略，不瞎猜）
    page_count: int = 0
    # 合辑才有：子相册的 (aid, 标题)，按站内原始顺序（新→旧）；调用方负责反转成阅读顺序
    chapter_ids: list[tuple[str, str]] = field(default_factory=list)
    # 章节列表自身的页数（合辑章节多时才 >1）
    chapter_last_page: int = 1


# 搜索结果条目：`<li class="li gallary_item">…</li>`，标题与封面都在 title/src 属性里
_SEARCH_ITEM = re.compile(
    r'<li[^>]*class="[^"]*\bgallary_item\b[^"]*"[^>]*>(.*?)</li>',
    re.DOTALL | re.IGNORECASE,
)
_SEARCH_AID = re.compile(r"/photos-index-aid-(\d+)\.html")
_SEARCH_TITLE_ATTR = re.compile(r'title="([^"]*)"', re.IGNORECASE)
_SEARCH_COVER = re.compile(r'<img[^>]+src="([^"]+)"', re.IGNORECASE)
_SEARCH_PAGE_COUNT = re.compile(r"(\d+)\s*張圖片")
_SEARCH_MAX_PAGE = re.compile(r"search/index\.php[^\"']*?[?&]p=(\d+)")


def search_path(keyword: str, page: int = 1) -> str:
    """站内搜索页路径；关键词必须 URL 编码（中文/空格/& 都会破坏查询串）。"""
    return SEARCH_PATH.format(
        keyword=quote(keyword, safe=""), page=max(1, int(page))
    )


def ranking_path(page: int = 1, period: str = "week") -> str:
    """收藏排行页路径；``period`` 取 week / month / total（对应周榜、月榜、总榜）。"""
    return RANKING_PATH.format(page=max(1, int(page)), period=period)


def parse_search_results(
    document: str, page: int = 1
) -> tuple[list[SearchHit], bool]:
    """解析搜索结果页，返回（条目，是否还有下一页）。

    列表页没有作者与标签，页数是「N張圖片」；解析不到条目时返回空列表而不是抛错，
    由调用方按「没搜到」展示——站点改版不该让整条搜索命令报未预期错误。
    分页器里的页码是绝对页码，要和当前页比较才知道后面还有没有。
    """
    hits: list[SearchHit] = []
    for block in _SEARCH_ITEM.findall(document):
        matched_aid = _SEARCH_AID.search(block)
        if matched_aid is None:
            continue
        matched_title = _SEARCH_TITLE_ATTR.search(block)
        title = ""
        if matched_title is not None:
            title = _WHITESPACE.sub(
                " ", html_module.unescape(matched_title.group(1))
            ).strip()
        cover = ""
        matched_cover = _SEARCH_COVER.search(block)
        if matched_cover is not None:
            cover = matched_cover.group(1).strip()
            if cover.startswith("//"):
                cover = f"https:{cover}"
        page_count = 0
        matched_count = _SEARCH_PAGE_COUNT.search(block)
        if matched_count is not None:
            page_count = int(matched_count.group(1))
        hits.append(
            SearchHit(
                comic_id=matched_aid.group(1),
                title=title,
                page_count=page_count,
                cover_url=cover,
            )
        )

    pages = [int(value) for value in _SEARCH_MAX_PAGE.findall(document)]
    has_more = max(pages) > page if pages else len(hits) >= 20
    return hits, has_more


def chapter_page_count(document: str) -> int:
    """章节列表最多翻到第几页：取分页器里出现过的最大页码。"""
    pages = [int(value) for value in _CHAPTER_PAGE_HREF.findall(document)]
    return max(pages) if pages else 1


def parse_album(document: str) -> AlbumPage:
    """解析详情页：标题、标签与合辑章节。

    标题缺失时按「游客可能拿不到内容」处理——上游遇到这种情况也是提示需要登录。
    """
    matched_title = _TITLE.search(document)
    title = _clean(matched_title.group(1)) if matched_title else ""
    if not title:
        raise ChannelError("没有解析到作品标题，可能是内容不存在或需要登录 wnacg")

    tags: list[str] = []
    block = _TAGS_BLOCK.search(document)
    if block:
        for raw in _TAG_LINK.findall(block.group(1)):
            tag = _clean(raw)
            if tag and tag not in tags:
                tags.append(tag)

    chapters: list[tuple[str, str]] = []
    seen: set[str] = set()
    for aid, raw_name in _CHAPTER_LINK.findall(document):
        if aid in seen:
            continue
        seen.add(aid)
        chapters.append((aid, _clean(raw_name) or aid))

    matched_pages = _PAGE_COUNT.search(document)
    return AlbumPage(
        title=title,
        tags=tags,
        page_count=int(matched_pages.group(1)) if matched_pages else 0,
        chapter_ids=chapters,
        chapter_last_page=chapter_page_count(document),
    )


def parse_chapter_ids(document: str) -> list[tuple[str, str]]:
    """只解析章节入口（合辑章节列表的第 2、3… 页用，这些页没有标题可依赖）。"""
    chapters: list[tuple[str, str]] = []
    seen: set[str] = set()
    for aid, raw_name in _CHAPTER_LINK.findall(document):
        if aid in seen:
            continue
        seen.add(aid)
        chapters.append((aid, _clean(raw_name) or aid))
    return chapters


def parse_gallery_images(document: str) -> list[str]:
    """从图址页里抠出全部图片地址，补全协议并去重（保持页面顺序）。"""
    urls: list[str] = []
    seen: set[str] = set()
    for raw in _IMAGE_URL.findall(document):
        # 页面里给的是协议相对地址（`//img…`），补成 https 直链
        url = "https://" + raw.lstrip("/")
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


# 按文件头判断真实格式：站点的图址扩展名不可信
_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
)


def sniff_image_suffix(payload: bytes) -> str | None:
    """按文件头判断图片真实后缀；不是图片则返回 None。

    站点的图址扩展名不可信：实测 `009.jpg` 实际是 WebP、`041.png` 才是 PNG。按真实格式
    落盘，下游（PDF/长图打包、用户解压后看图）才不会踩「扩展名与内容不符」；
    顺带把「200 但返回风控页/HTML」这种假成功挡掉，不写进产物。
    """
    if len(payload) < 12:
        return None
    for signature, suffix in _IMAGE_SIGNATURES:
        if payload.startswith(signature):
            return suffix
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return ".webp"
    if payload[4:8] == b"ftyp" and payload[8:12] in (b"avif", b"avis"):
        return ".avif"
    return None


def gallery_path(gallery_id: str) -> str:
    """详情页路径 → 图址页路径（把 `-index-` 换成 `-gallery-`）。"""
    return f"/photos-gallery-aid-{gallery_id}.html"


def album_path(gallery_id: str) -> str:
    return f"/photos-index-aid-{gallery_id}.html"


def chapter_list_path(gallery_id: str, page: int) -> str:
    return f"/photos-index-aid-{gallery_id}-page-{page}.html"


def _clean(fragment: str) -> str:
    """去标签、反转义、压空白：页面里的标题与标签都带零碎的 HTML。"""
    return _WHITESPACE.sub(" ", html_module.unescape(_TAG_STRIP.sub("", fragment))).strip()


class WnacgSite:
    """站内页面抓取器：镜像降级 + 限速 + Cloudflare 兜底。

    会话在渠道的一次任务里复用（`async with`），因此 Cloudflare 的 cookie 能跨请求留存；
    图片下载不走这里（图床是独立域名、并发在 `downloader.py`），只有图片被风控时才回落到
    `fetch_bytes()` 用浏览器指纹重取一次。
    """

    def __init__(
        self, *, domains: list[str], timeout: int, proxy: str = ""
    ) -> None:
        self._domains = [item.strip().strip("/") for item in domains if item.strip()]
        if not self._domains:
            raise ChannelError("未配置任何 wnacg 站点域名，请在渠道配置里填写")
        self._timeout = max(1, timeout)
        self._proxy = proxy.strip()
        self._session: Any = None
        self._request_times: list[float] = []
        self._throttle_lock = asyncio.Lock()
        self._scraper: Any = None
        self._scraper_lock = threading.Lock()
        # 本轮里哪条线路好用：成功过的置顶，超时过的排到最后（不删——可能只是瞬断）
        self._winner: str | None = None
        self._dead: set[str] = set()
        # 抢线窗口不超过单次请求超时的一半：超时本身就短的配置上再加一层等待没有意义
        self._hedge_delay = min(HEDGE_SECONDS, self._timeout / 2)

    # ---- 生命周期 ----
    async def __aenter__(self) -> WnacgSite:
        if aiohttp is None:
            raise ChannelError("缺少 aiohttp 依赖，暂时用不了 wnacg：请联系管理员安装后重载插件")
        self._session = aiohttp.ClientSession(
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            # 代理只从配置来：开关关掉时是真直连，不受容器环境变量影响
            trust_env=False,
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ---- 对外抓取：站内路径（会按镜像清单降级） ----
    async def fetch_page(self, path: str) -> str:
        """抓一个站内页面：优先用本轮验证过好用的域名，主域名不回就并发抢下一个。

        一次下载要连续抓详情页、图址页好几页，如果每页都在死域名上等满
        `request_timeout` 才换，用户看到的就是「卡好几分钟、还以为是插件在重下」。
        这里的做法：记住哪条线路成功过并置顶；某条线路超过抢线窗口没回，就把下一个
        候选一起打出去，谁先成功用谁——赢家成为后续请求的首选。
        """
        order = self._domain_order()
        pending: dict[asyncio.Task[str], str] = {}
        last_error: Exception | None = None
        index = 0
        try:
            while True:
                # 还有候选就再起一个（第一次是首选域名，之后是抢线/降级）
                if index < len(order):
                    domain = order[index]
                    index += 1
                    pending[asyncio.create_task(self._fetch_domain(domain, path))] = domain
                if not pending:
                    break
                # 还有候选时才需要抢线窗口；已经在跑最后一条线路就照常等它自己超时
                wait = self._hedge_delay if index < len(order) else None
                done, _ = await asyncio.wait(
                    set(pending), timeout=wait, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    # 窗口内谁都没回：再起下一个候选，让两条线路并行跑
                    logger.warning(
                        f"[{PLUGIN_NAME}] wnacg {order[index - 1]} 超过 "
                        f"{self._hedge_delay:.0f}s 没回，同时试下一个域名"
                    )
                    continue
                for task in done:
                    domain = pending.pop(task)
                    error = task.exception()
                    if error is None:
                        self._mark_alive(domain)
                        return task.result()
                    if not isinstance(error, ChannelError):
                        # 「线路不通」才换线；其它异常是代码问题，冒充成换线只会把 bug 藏掉
                        raise error
                    last_error = error
                    self._mark_dead(domain)
                    logger.warning(
                        f"[{PLUGIN_NAME}] wnacg 抓取 https://{domain}{path} 失败，"
                        f"换下一个域名：{error}"
                    )
        finally:
            # 拿到页面后，还在飞的抢线请求没有意义了：收掉，别继续占带宽与站点配额
            for task in pending:
                task.cancel()
        logger.warning(f"[{PLUGIN_NAME}] wnacg 页面抓取全部域名失败：{last_error}")
        raise ChannelUnreachable("页面打不开：稍后重试；一直失败请检查站点域名或开代理")

    async def _fetch_domain(self, domain: str, path: str) -> str:
        """抓一条线路；异常原样抛给 fetch_page，由它决定换哪条。"""
        base = f"https://{domain}"
        return await self._get_text(f"{base}{path}", referer=f"{base}/")

    # ---- 线路记忆 ----
    def _domain_order(self) -> list[str]:
        """候选顺序：成功过的置顶，其余按配置顺序，本轮超时过的排到最后。"""
        alive = [d for d in self._domains if d not in self._dead]
        dead = [d for d in self._domains if d in self._dead]
        if self._winner is None:
            return alive + dead
        return [self._winner, *[d for d in alive if d != self._winner], *dead]

    def _mark_alive(self, domain: str) -> None:
        """记下这条线路好用：后续请求先走它，省掉一次抢线。"""
        self._winner = domain
        self._dead.discard(domain)

    def _mark_dead(self, domain: str) -> None:
        """这条线路这轮不通：排到最后，别再让每一页都在它身上等满超时。"""
        self._dead.add(domain)
        if self._winner == domain:
            # 刚用过的好线路也可能中途挂掉：清掉标记，下一轮重新按候选顺序挑
            self._winner = None

    # ---- 对外抓取：图床绝对地址（图片风控时由下载器调用） ----
    async def fetch_bytes(self, url: str) -> bytes | None:
        try:
            return await self._get_bytes(url)
        except ChannelError as exc:
            logger.debug(f"[{PLUGIN_NAME}] wnacg 图床兜底取图失败 {url}：{exc}")
            return None

    @property
    def referer(self) -> str:
        # 优先报本轮真正在用的那条线路：Referer 与请求域名对不上容易被判成盗链
        return f"https://{self._winner or self._domains[0]}/"

    # ---- 内部 ----
    async def _get_text(self, url: str, *, referer: str | None = None) -> str:
        status, payload = await self._request(url, binary=False, referer=referer)
        text = payload if isinstance(payload, str) else payload.decode("utf-8", "ignore")
        if text.strip():
            return text
        logger.warning(f"[{PLUGIN_NAME}] wnacg 页面返回空内容（HTTP {status}）：{url}")
        raise ChannelUnreachable("页面返回了空内容：稍后重试或换一个域名")

    async def _get_bytes(self, url: str) -> bytes:
        status, payload = await self._request(url, binary=True)
        if status != 200 or not payload:
            logger.warning(f"[{PLUGIN_NAME}] wnacg 图片请求失败（HTTP {status}）：{url}")
            raise ChannelError(f"图片没取到（HTTP {status}）：稍后重试")
        return payload

    async def _request(
        self, url: str, *, binary: bool, referer: str | None = None
    ) -> tuple[int, Any]:
        """发一次请求；遇到 Cloudflare 状态码时改用浏览器指纹兜底一次。"""
        await self._throttle()
        assert self._session is not None
        try:
            async with self._session.get(
                url,
                timeout=self._timeout,
                proxy=self._proxy or None,
                headers={"Referer": referer or self.referer},
            ) as response:
                status = response.status
                if status == 200:
                    payload: Any = (
                        await response.read() if binary else await response.text()
                    )
                    return status, payload
        except (asyncio.TimeoutError, OSError) as exc:
            logger.warning(f"[{PLUGIN_NAME}] wnacg 请求 {url} 失败：{exc}")
            raise ChannelError("请求没发出去：稍后重试；一直失败请在该渠道配置里开代理") from exc

        if status in _CHALLENGE_STATUS:
            logger.info(
                f"[{PLUGIN_NAME}] wnacg 返回 HTTP {status}（疑似风控），改用抓页器重试：{url}"
            )
            return await asyncio.to_thread(self._fetch_via_scraper, url, binary)
        if status == 404:
            raise ChannelError(
                "内容不存在或需要登录 wnacg（游客访问部分图集与分类会返回 404）"
            )
        logger.warning(f"[{PLUGIN_NAME}] wnacg 页面返回 HTTP {status}：{url}")
        raise ChannelUnreachable(f"页面返回 HTTP {status}：稍后重试或换一个域名")

    async def _throttle(self) -> None:
        """滑动窗口限速：超过配额就等到窗口里最老的那次请求过期。"""
        while True:
            wait = 0.0
            async with self._throttle_lock:
                now = time.monotonic()
                self._request_times = [
                    stamp for stamp in self._request_times if now - stamp <= 60
                ]
                if len(self._request_times) < PAGE_REQUESTS_PER_MINUTE:
                    self._request_times.append(now)
                    return
                wait = 60 - (now - self._request_times[0])
            logger.info(
                f"[{PLUGIN_NAME}] wnacg 已达 {PAGE_REQUESTS_PER_MINUTE} 次/分钟上限，等待 {wait:.0f}s"
            )
            await asyncio.sleep(max(wait, 0.5))

    def _fetch_via_scraper(self, url: str, binary: bool) -> tuple[int, Any]:
        """Cloudflare 兜底：用 cloudscraper 的浏览器指纹再取一次（同步，跑在线程里）。"""
        session = self._scraper_or_raise()
        with self._scraper_lock:
            response = session.get(url, timeout=self._timeout)
        if response.status_code != 200:
            raise ChannelError(
                f"抓页器返回 HTTP {response.status_code}（多半是 Cloudflare 挑战）：{url}"
            )
        return response.status_code, response.content if binary else response.text

    def _scraper_or_raise(self) -> Any:
        if self._scraper is not None:
            return self._scraper
        try:
            import cloudscraper
        except ImportError as exc:  # pragma: no cover - 依赖缺失时的降级路径
            raise ChannelError(
                "绕过 wnacg 的 Cloudflare 风控需要 cloudscraper，请安装依赖后重载插件"
            ) from exc
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True}
        )
        scraper.headers.update({"User-Agent": USER_AGENT})
        scraper.trust_env = False
        # 显式给定代理：为空时置空字典，避免容器里的系统代理变量把请求绕到不存在的代理
        scraper.proxies = (
            {"http": self._proxy, "https": self._proxy} if self._proxy else {}
        )
        self._scraper = scraper
        return scraper


def normalize_url_id(raw: str) -> str | None:
    """从站内链接里取出相册 ID；合辑子相册链接带 sid 时以 sid 为准（它才是相册 itself）。"""
    matched = _ALBUM_IN_TEXT.search(raw)
    if not matched:
        return None
    aid, sid = matched.group(1), matched.group(2)
    return sid or aid


def first_digits(raw: str) -> str | None:
    matched = _FIRST_DIGITS.search(raw)
    return matched.group(0) if matched else None
