"""紳士漫畫（wnacg）渠道的 `BaseChannel` 实现：拿 ID → 取元信息 → 下载图片。

站点是「相册（aid）→ 章节/图址页 → 图片直链」的结构，与 JM 相近：

- **单本相册**：详情页只有标题与标签，图址页 `/photos-gallery-aid-<aid>.html` 直接列出整本图址；
- **合辑**：详情页带章节入口，每个入口的 `data-chid` 是一个**子相册自己的 aid**，
  所以合辑要按章节逐个取图址页，图片落进 `work_dir/01`、`02`… 子目录（`core/packer.py`
  的 `collect_images` 本来就按「章节目录/页码」递归收集并做自然排序）。
  **注意**：合辑这条分支目前只有上游实现的依据，本地抓到的样本都是单本相册，尚未拿真实合辑
  跑通过——首次遇到合辑出问题时先查这里（`_load_album` 的章节分页与排序）。

打包、加密、发送都在上层，这里看不到任何 zip/pdf/密码逻辑。
"""

from __future__ import annotations

import time

from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

from astrbot.api import logger

from ....domain import (
    ChapterEntry,
    ChapterError,
    ChapterSpec,
    ChannelError,
    ComicMeta,
    DownloadedComic,
    DownloadError,
    PluginSettings,
    RankingItem,
    RankingPage,
    RankingUnsupportedError,
    SearchItem,
    SearchPage,
    SearchQuery,
    select_entries,
)
from ....domain.models import ChannelSelfcheck
from ....domain.constants import PLUGIN_NAME
from ....utils import split_link
from ...domain_race import ProbeFn, http_probe
from ...estimate import http_size
from ...channel import (
    BaseChannel,
    CancelToken,
    ProgressCallback,
    split_option_list,
)
from ...progress import ProgressHeartbeat
from ...search_query import fallback_note, plain_search_text
from .constants import (
    DEFAULT_IMAGE_CONCURRENCY,
    DEFAULT_IMAGE_RETRY_TIMES,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_SITE_DOMAINS,
    USER_AGENT,
)
from .downloader import DownloadStats, ImageDownloader
from .progress import (
    DownloadSession,
    cancel_active_downloads,
    format_size,
    register_session,
    unregister_session,
)
from .site import (
    ranking_path,
    AlbumPage,
    WnacgSite,
    album_path,
    chapter_list_path,
    first_digits,
    gallery_path,
    normalize_url_id,
    parse_album,
    parse_chapter_ids,
    parse_gallery_images,
    parse_search_results,
    search_path,
    sniff_image_suffix,
)


# 榜单窗口 → 站内排行页的 period 取值。站内没有日榜，最小粒度是一周
_BOARD_PERIOD = {"week": "week", "month": "month", "all": "total"}


def _chapter_entries(album: AlbumPage) -> list[ChapterEntry]:
    """把合辑的子相册列表收敛成 1 基序号 + 标题；单本相册返回空清单。"""
    return [
        ChapterEntry(index=position, title=title)
        for position, (_, title) in enumerate(album.chapter_ids, start=1)
    ]


class WnacgChannel(BaseChannel):
    """按作品/相册 ID 下载整本紳士漫畫作品。"""

    name: ClassVar[str] = "wnacg"
    command: ClassVar[str] = "wnacg"
    command_aliases: ClassVar[tuple[str, ...]] = ("ssmh", "wn")
    display_name: ClassVar[str] = "紳士漫畫"
    website: ClassVar[str] = "https://www.wnacg.site"
    link_template: ClassVar[str] = "https://www.wnacg.site/photos-index-aid-<ID>.html"
    # 大陆线路实测可直连，默认直连；超时或被墙时由用户自己打开「使用代理」
    default_use_proxy: ClassVar[bool] = False
    requires: ClassVar[tuple[str, ...]] = ("aiohttp",)
    # 只有「合辑」才分章节（每个章节是一个子相册）；单本相册没有章节，按整本下
    chapter_unit: ClassVar[str] = "章"

    def __init__(self, options: Mapping[str, Any], settings: PluginSettings) -> None:
        super().__init__(options, settings)
        # fetch_meta 刚解析过的详情直接复用，download 不必再抓一次详情页
        self._albums: dict[str, AlbumPage] = {}

    @classmethod
    def default_options(cls) -> dict[str, Any]:
        """内置渠道默认启用：域名用实测可用的两个镜像，代理默认关（大陆可直连）。"""
        return {
            "enable": True,
            "site_domains": DEFAULT_SITE_DOMAINS,
            "request_timeout": DEFAULT_REQUEST_TIMEOUT,
            "max_concurrent_images": DEFAULT_IMAGE_CONCURRENCY,
            "retry_times": DEFAULT_IMAGE_RETRY_TIMES,
            "use_proxy": False,
        }

    # ---- ID 解析 ----
    def match_link(self, text: str) -> str | None:
        # `/photos-…-aid-<id>.html` 是本站独有的相册路径形状，镜像域名换掉也不影响识别
        _, path = split_link(text)
        return normalize_url_id(path) if path else None

    def normalize_id(self, raw: str) -> str:
        """站内链接取 aid（合辑子相册链接取 sid），纯数字直接当相册 ID。"""
        text = (raw or "").strip()
        if not text:
            raise ChannelError(f"请提供作品 ID 或链接，例如 /{self.display_command} 401500")

        from_url = normalize_url_id(text)
        if from_url:
            return from_url
        digits = first_digits(text)
        if digits:
            return digits
        raise ChannelError("无法从输入中识别出紳士漫畫作品 ID，请直接给出数字 ID")

    # ---- 元信息 ----
    async def fetch_meta(self, comic_id: str, work_dir: Path) -> ComicMeta:
        site = await self._site()
        async with site:
            album = await self._load_album(site, comic_id)
        self._albums[comic_id] = album
        return self._build_meta(comic_id, album)

    # ---- 章节 ----
    async def fetch_chapters(self, comic_id: str) -> list[ChapterEntry]:
        """列出合辑的章节。单本相册没有章节可分，直接报清楚而不是回一份空清单。"""
        album = self._albums.get(comic_id)
        if album is None:
            site = await self._site()
            async with site:
                album = await self._load_album(site, comic_id)
        entries = _chapter_entries(album)
        if not entries:
            raise ChapterError(
                "这本是单本相册、本身不分章节；去掉「章节」直接下载整本即可"
            )
        return entries

    # ---- 下载 ----
    async def download(
        self,
        comic_id: str,
        work_dir: Path,
        on_progress: ProgressCallback | None = None,
        cancel: CancelToken | None = None,
        chapters: ChapterSpec | None = None,
    ) -> DownloadedComic:
        album = self._albums.pop(comic_id, None)
        chapters_label = ""
        session = DownloadSession(comic_id=comic_id, cancel=cancel)
        register_session(session)
        totals = DownloadStats()
        galleries_parsed = 0
        heartbeat = ProgressHeartbeat(session.state, on_tick=on_progress)
        heartbeat.start()
        try:
            site = await self._site()
            async with site:
                if album is None:
                    # 插件重载或任务重试会走到这里：重新解析一次详情，不依赖上一次的缓存
                    album = await self._load_album(site, comic_id)

                # 单本相册：整本的图址都在自己的图址页；合辑：每个章节一个子相册
                targets = album.chapter_ids or [(comic_id, album.title)]
                if chapters is not None:
                    # 章节筛选在取图址页之前完成：越界立刻报错，也不白抓几百章的页面
                    entries = _chapter_entries(album)
                    if not entries:
                        raise ChapterError(
                            "这本是单本相册、本身不分章节；去掉「章节」直接下载整本即可"
                        )
                    wanted = {
                        entry.index for entry in select_entries(entries, chapters)
                    }
                    targets = [
                        target
                        for position, target in enumerate(targets, start=1)
                        if position in wanted
                    ]
                    chapters_label = chapters.label(len(entries))
                    logger.info(
                        f"[{PLUGIN_NAME}] wnacg 只下 {comic_id} 的 {chapters_label}"
                        f"（共 {len(entries)} 章）"
                    )
                logger.info(
                    f"[{PLUGIN_NAME}] 开始下载 wnacg {comic_id}：{len(targets)} 个相册，"
                    f"网络 {self.proxy_summary()}"
                )

                for index, (gallery_id, chapter_name) in enumerate(targets, 1):
                    if session.stopped:
                        logger.warning(f"[{PLUGIN_NAME}] wnacg {comic_id} 收到中断，提前收工")
                        break

                    document = await site.fetch_page(gallery_path(gallery_id))
                    urls = parse_gallery_images(document)
                    if not urls:
                        logger.warning(
                            f"[{PLUGIN_NAME}] wnacg 相册 {gallery_id} 没解析到图址，跳过："
                            f"{chapter_name}"
                        )
                        continue

                    galleries_parsed += 1
                    session.total += len(urls)
                    target_dir = (
                        work_dir if len(targets) == 1 else work_dir / f"{index:02d}"
                    )
                    stats = await self._build_downloader(site).download(
                        urls, target_dir, session=session, on_progress=on_progress
                    )
                    totals.total += stats.total
                    totals.success += stats.success
                    totals.failed += stats.failed
        finally:
            await heartbeat.stop()
            unregister_session(session)

        if galleries_parsed == 0:
            raise DownloadError(
                "没有解析到任何图片地址，可能是内容需要登录 wnacg 才能查看，或站点结构已变化"
            )
        if totals.success <= 0:
            raise DownloadError(
                f"图片一张都没下载成功（共 {totals.total} 张），可能是图床风控、图址签名过期"
                "或网络不通；可在渠道配置里开启代理后重试"
            )
        if totals.failed:
            logger.warning(
                f"[{PLUGIN_NAME}] wnacg {comic_id} 有 {totals.failed}/{totals.total} 张图片失败，产物将缺页"
            )
        logger.info(
            f"[{PLUGIN_NAME}] 下载结束 wnacg {comic_id}：{totals.success}/{totals.total} 张 · "
            f"{format_size(session.bytes_downloaded)} · 耗时 {session.elapsed():.1f}s"
        )
        return DownloadedComic(
            meta=self._build_meta(comic_id, album),
            source_dir=work_dir,
            image_count=totals.success,
            failed_images=totals.failed,
            chapters_label=chapters_label,
        )

    # ---- 抽样估体积 ----
    async def sample_image_urls(self, comic_id: str) -> list[str]:
        """抓一次图址页取前几张：详情页本身没有图址，这是拿到图片地址的最短路径。

        合辑取第 1 章——量平均单张体积不需要跨章节，各章清晰度一致。
        """
        try:
            site = await self._site()
            async with site:
                album = self._albums.get(comic_id)
                if album is None:
                    album = await self._load_album(site, comic_id)
                gallery_id = album.chapter_ids[0][0] if album.chapter_ids else comic_id
                document = await site.fetch_page(gallery_path(gallery_id))
        except ChannelError as exc:
            logger.info(
                f"[{PLUGIN_NAME}] {self.display_name} {comic_id} 取图址失败，"
                f"本次按固定单张体积估算：{exc}"
            )
            return []
        return parse_gallery_images(document)[:10]

    async def sample_image_size(self, url: str) -> int:
        """图床按 Referer 校验来源，缺了会拿到防盗链页。"""
        return await http_size(
            url,
            proxy=self._proxy(),
            headers={"User-Agent": USER_AGENT, "Referer": "https://www.wnacg.com/"},
        )

    # ---- 封面 ----
    async def fetch_cover(self, comic_id: str) -> bytes | None:
        """只取第 1 个相册的第 1 张图，供面板的「从渠道拉封面」用。

        详情页本身没有图址，图址在 `-gallery-` 页里，所以这里多抓一次图址页：合辑取第 1 章
        （整本的第 1 张就落在那章里）。图片走 `WnacgSite.fetch_bytes`，与下载器的风控兜底同路。
        """
        try:
            site = await self._site()
            async with site:
                album = await self._load_album(site, comic_id)
                gallery_id = album.chapter_ids[0][0] if album.chapter_ids else comic_id
                document = await site.fetch_page(gallery_path(gallery_id))
                urls = parse_gallery_images(document)
                if not urls:
                    raise ChannelError(
                        "图址页里没有解析到图片地址，可能是内容需要登录或站点结构已变化"
                    )
                payload = await site.fetch_bytes(urls[0])
        except ChannelError as exc:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 取封面失败 {self.display_name} {comic_id}：{exc}"
            )
            return None
        if not payload:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 取封面失败 {self.display_name} {comic_id}："
                "图床没有返回图片（可能风控或图址签名已过期）"
            )
            return None
        if sniff_image_suffix(payload) is None:
            # 200 但不是图片：多半是风控页/错误页，面板拿去当封面只会显示一个裂图
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 取封面失败 {self.display_name} {comic_id}："
                f"图床返回的不是图片（{len(payload)} 字节）"
            )
            return None
        return payload

    # ---- 搜索 ----
    async def search(
        self, query: SearchQuery, limit: int = 5, page: int = 1
    ) -> SearchPage:
        """站内搜索页；复用 WnacgSite 的镜像降级、限速与 Cloudflare 兜底。

        搜索页只收 ``q`` 一个关键词，没有字段筛选参数；前缀条件按关键词搜索并标注。
        """
        keyword = plain_search_text(query)
        site = await self._site()
        async with site:
            document = await site.fetch_page(search_path(keyword, page=page))
        hits, has_more = parse_search_results(document, page=page)
        items = [
            SearchItem(
                channel=self.name,
                comic_id=hit.comic_id,
                title=hit.title,
                page_count=hit.page_count,
                cover_url=hit.cover_url,
            )
            for hit in hits[: max(1, limit)]
        ]
        return SearchPage(
            channel=self.name,
            keyword=query.raw,
            items=items,
            has_more=has_more or len(hits) > len(items),
            note=fallback_note(query),
        )

    # ---- 排行榜 ----
    ranking_boards: ClassVar[tuple[str, ...]] = ("week", "month", "all")

    async def ranking(
        self, board: str, page: int = 1, limit: int = 10, offset: int = 0
    ) -> RankingPage:
        """站内收藏排行（「排行榜」）：按收藏数排，只有周/月/总三档，没有日榜。

        排行页与搜索页共用同一套列表结构（`li.gallary_item`），所以复用同一个解析器；
        注意它会占下载的页面配额（站点按每分钟 50 次限速）。
        """
        period = _BOARD_PERIOD.get(board)
        if period is None:
            raise RankingUnsupportedError(f"紳士漫畫没有「{board}」这一档榜单")
        site = await self._site()
        async with site:
            document = await site.fetch_page(ranking_path(page=page, period=period))
        hits, has_more = parse_search_results(document, page=page)
        candidates = [
            RankingItem(
                channel=self.name,
                comic_id=hit.comic_id,
                title=hit.title,
                page_count=hit.page_count,
                cover_url=hit.cover_url,
                rank=index + 1,
            )
            for index, hit in enumerate(hits)
        ]
        begin = max(0, int(offset))
        window = candidates[begin : begin + max(1, int(limit))]
        exhausted = begin + len(window) >= len(candidates)
        return RankingPage(
            channel=self.name,
            board=board,
            items=window,
            has_more=(not exhausted) or has_more,
            exhausted=exhausted,
        )

    def cancel_downloads(self) -> list[str]:
        """插件卸载时调用：让进行中的下载尽快收工并返回其状态（供上层写日志）。"""
        return cancel_active_downloads()

    # ---- 内部 ----
    def _build_meta(self, comic_id: str, album: AlbumPage) -> ComicMeta:
        """详情页 → 元信息。页数取「頁數：NP」，章节数只对合辑有意义（单本相册算 1 章）。"""
        return ComicMeta(
            channel=self.name,
            comic_id=comic_id,
            title=album.title,
            page_count=album.page_count,
            chapter_count=len(album.chapter_ids) or 1,
            # 详情页标签动辄几十个，全塞进结果摘要只会喧宾夺主
            tags=album.tags[:12],
        )

    async def _load_album(self, site: WnacgSite, comic_id: str) -> AlbumPage:
        """抓详情页；合辑的章节入口可能分页，逐页补全。"""
        album = parse_album(await site.fetch_page(album_path(comic_id)))
        if album.chapter_last_page > 1:
            for page in range(2, album.chapter_last_page + 1):
                document = await site.fetch_page(chapter_list_path(comic_id, page))
                for item in parse_chapter_ids(document):
                    if item not in album.chapter_ids:
                        album.chapter_ids.append(item)
        # 站内章节按「新→旧」排列，反转一次得到阅读顺序（与打包顺序一致）
        album.chapter_ids.reverse()
        return album

    async def _site(self) -> WnacgSite:
        domains = self.opt_list("site_domains")
        if not domains:
            raise ChannelError("未配置任何 wnacg 站点域名，请在渠道配置里填写")
        return WnacgSite(
            domains=await self._ranked_domains(domains),
            timeout=self.opt_int("request_timeout", DEFAULT_REQUEST_TIMEOUT, minimum=1),
            proxy=self._proxy(),
        )

    async def _ranked_domains(self, domains: list[str]) -> list[str]:
        """按实测速度排序，与 JM / Hanime1 共用同一套「下载前测速」。

        排序换来的是「开局走对线路」：站点镜像常有连得上但没响应的节点，按配置顺序
        一条条等超时，一次下载要白等好几轮。测速不可用（关着、只有一个候选、全灭）时
        原样返回配置顺序——抓页器那边还有抢线兜底，不会因此卡住。
        """
        if len(domains) < 2:
            return domains
        ranked = await self.ordered_domains(
            domains, self._page_probe(), label="站点域名"
        )
        return ranked or domains

    def _page_probe(self) -> ProbeFn:
        """探测面是站点首页：只关心这条线路通不通、有多快。"""
        return http_probe(
            lambda domain: f"https://{domain}/",
            proxy=self._proxy(),
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
            },
        )

    def _build_downloader(self, site: WnacgSite) -> ImageDownloader:
        return ImageDownloader(
            site=site,
            headers={
                # 图床校验来源与 UA：缺了 Referer 部分节点会直接回 403
                "User-Agent": USER_AGENT,
                "Referer": site.referer,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            proxy=self._proxy(),
            timeout=self.opt_int("request_timeout", DEFAULT_REQUEST_TIMEOUT, minimum=1),
            max_concurrent=self.opt_int(
                "max_concurrent_images", DEFAULT_IMAGE_CONCURRENCY, minimum=1
            ),
            retry_times=self.opt_int("retry_times", DEFAULT_IMAGE_RETRY_TIMES, minimum=0),
        )

    async def selfcheck(self, timeout: float = 15.0) -> ChannelSelfcheck:
        """打站点首页：这个渠道的每一条路（搜索、下载、取元信息）都要先过 Cloudflare，
        首页能打开基本就说明这一趟能走通。
        """
        missing = self.missing_requirement()
        if missing is not None:
            return self._selfcheck_blocked(f"缺少运行依赖 {missing}", f"pip install {missing}，装好后重载插件")
        if not self.enabled:
            return self._selfcheck_blocked("渠道未启用", "在插件配置里打开它")

        started = time.monotonic()
        proxy, proxy_source = self.resolve_proxy()
        domains = self.opt_list("site_domains") or split_option_list(DEFAULT_SITE_DOMAINS)
        # 逐个试：站点给多条域名就是用来降级的，只试第一条会把「换个域名就好」误报成挂了
        timing, url = await self._selfcheck_first_reachable(
            [f"https://{domain}/" for domain in domains],
            proxy=proxy,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
            # 紳士漫畫挡在 Cloudflare 后面，挑战页本身是 200：不识别出来会误报「通了」
            reject_markers=(b"Just a moment", b"cf-browser-verification"),
            started=started,
            timeout=timeout,
        )
        return self._selfcheck_result(timing, url, proxy_source, started)

    def _proxy(self) -> str:
        """本渠道这一趟要走的代理（详见 `BaseChannel.resolve_proxy`）。"""
        return self.resolve_proxy()[0]


__all__ = ["WnacgChannel"]
