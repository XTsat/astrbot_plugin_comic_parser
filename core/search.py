"""搜索业务：单渠道超时、全渠道聚合、短时缓存、本地翻页与结果渲染。

搜索**不进入** `DownloadTask`：它只需要向上游要一页结果，没有 work_dir、元信息与打包。
聚合搜索的关键是「不能被一个慢渠道拖死」：每个渠道单独 `wait_for`，到点记为跳过，
其余渠道的结果照常返回；渠道之间并发执行，因此总耗时接近单个超时，而不是各渠道相加。

翻页是**本地翻页**：上游一次请求取回整页（通常 20–50 条）放进会话缓冲，展示层再按
「单渠道结果条数 / 聚合结果条数」切片。缓冲用完才带上游页码取下一页——展示页与上游页
不是一一对应，翻几页才需要打一次上游。条目只追加不移动，已经展示过的编号不会变，
按序号下载才不会下错。
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from astrbot.api import logger

from ..domain import (
    PLUGIN_NAME,
    PluginError,
    PluginSettings,
    SearchItem,
    SearchPage,
    SearchQuery,
    SearchUnsupportedError,
)
from ..domain.constants import (
    SEARCH_CACHE_MAX_ENTRIES,
    SEARCH_INDEX_HINT_MAX,
    SEARCH_MAX_TEXT_CHARS,
    SEARCH_PAGE_COUNT_BUDGET,
    SEARCH_RESULT_MAX_SESSIONS,
    SEARCH_RESULT_TTL,
    SEARCH_UPSTREAM_FETCH_LIMIT,
)
from ..utils import truncate_keep_tail
from ..utils.title import AI_MARK_BADGE, has_ai_mark
from .channel import BaseChannel, search_proxy_override
from .estimate import size_text_for
from .result_line import render_item, starts_item
from .search_query import parse_search_query
from .title_mapping import map_title

_WHITESPACE = re.compile(r"\s+")
# 标题/作者的展示上限：搜索结果里常有整段宣传语，原样发出去会刷屏
_TITLE_LIMIT = 42
_AUTHOR_LIMIT = 16


@dataclass(slots=True)
class SearchOutcome:
    """一个渠道的搜索结果：成功、空结果或失败都收在这一层，聚合层不抛异常。"""

    channel: BaseChannel
    page: SearchPage | None = None
    error: str = ""
    timed_out: bool = False
    elapsed: float = 0.0


# 聚合搜索的进度回调：(已有结果的渠道数, 渠道总数)；命令层据此决定要不要发文本进度
SearchProgressCallback = Callable[[int, int], Awaitable[None]]
# 翻页需要去上游取下一页时的通知；本地缓冲够翻页时不会调用
SearchFetchCallback = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class _CacheEntry:
    stored_at: float
    page: SearchPage


@dataclass(slots=True)
class _SearchSession:
    """一次搜索的翻页状态与已展示结果，按会话保存。

    条目只在末尾追加：先按渠道轮流取，再按展示页切片。上游数据晚到时只往后加，
    已经展示过的编号不会变，按序号下载才不会下错。
    """

    stored_at: float
    query: SearchQuery
    aggregate: bool
    order: list[str]  # 渠道名，决定轮流取与展示的顺序
    page: int = 1
    buffers: dict[str, list[SearchItem]] = field(default_factory=dict)
    consumed: dict[str, int] = field(default_factory=dict)
    upstream_pages: dict[str, int] = field(default_factory=dict)
    has_more: dict[str, bool] = field(default_factory=dict)
    totals: dict[str, int | None] = field(default_factory=dict)
    entries: list[tuple[str, SearchItem]] = field(default_factory=list)
    mapping_scope: str = "search"


class SearchService:
    """搜索编排：超时、缓存、冷却、翻页与文本渲染。"""

    def __init__(
        self,
        channels: dict[str, BaseChannel],
        settings: PluginSettings,
    ) -> None:
        self.channels = channels
        self.settings = settings
        self._cache: dict[tuple[str, str, int], _CacheEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_search: dict[str, float] = {}
        self._searched_at: dict[str, float] = {}
        self._sessions: dict[str, _SearchSession] = {}

    # ---- 能力与冷却 ----
    def parse_query(self, raw: str) -> SearchQuery:
        """解析用户输入；语法错误由调用方按 `SearchQueryError` 展示。"""
        return parse_search_query(raw)

    def searchable(self) -> list[BaseChannel]:
        """启用且实现了搜索的渠道，保持注册顺序（结果展示顺序也与之一致）。"""
        return [
            channel
            for channel in self.channels.values()
            if channel.enabled and channel.supports_search
        ]

    def begin(self, session_id: str) -> str | None:
        """记录一次搜索请求；冷却期内返回面向用户的拒绝文案。

        冷却比下载防抖短得多，且只拦「同一会话连续搜索」——搜索结果会被缓存，
        正常翻看/换关键词不受影响。
        """
        now = time.monotonic()
        interval = max(0, int(getattr(self.settings, "search_cooldown", 0)))
        if interval > 0:
            last = self._last_search.get(session_id)
            if last is not None:
                remain = interval - (now - last)
                if remain > 0:
                    return f"⏳ 搜索太快了，请 {math.ceil(remain)} 秒后再试"
            self._last_search[session_id] = now
            if len(self._last_search) > 512:
                # 会话数量不可控，超限时清掉已过冷却期的记录；搜索冷却只是防刷，不必精确
                cutoff = now - interval
                for key, value in list(self._last_search.items()):
                    if value < cutoff:
                        self._last_search.pop(key, None)

        # 放行的搜索才留痕：冷却关掉时也要记，否则「序号过期」没法解释
        self._searched_at[session_id] = now
        self._prune_searched_at(now)
        return None

    def session_active(self, session_id: str) -> bool:
        """本会话是否还有仍然有效的搜索结果（序号路由/翻页据此决定问哪个服务）。"""
        session = self._sessions.get(session_id)
        if session is None:
            return False
        if time.monotonic() - session.stored_at > SEARCH_RESULT_TTL:
            self._sessions.pop(session_id, None)
            return False
        return True

    def _prune_searched_at(self, now: float) -> None:
        """搜索留痕只用于解释序号失效，条数不可控：超限时先清过期的，再丢最早的。"""
        if len(self._searched_at) <= SEARCH_RESULT_MAX_SESSIONS:
            return
        cutoff = now - SEARCH_RESULT_TTL
        for key, value in list(self._searched_at.items()):
            if value < cutoff:
                self._searched_at.pop(key, None)
        overflow = len(self._searched_at) - SEARCH_RESULT_MAX_SESSIONS
        if overflow > 0:
            oldest = sorted(
                self._searched_at, key=lambda key: self._searched_at[key]
            )[:overflow]
            for key in oldest:
                self._searched_at.pop(key, None)

    # ---- 单渠道搜索 ----
    async def search_one(
        self, channel: BaseChannel, query: SearchQuery, page: int = 1
    ) -> SearchOutcome:
        """搜一个渠道的上游第 ``page`` 页；超时/失败都收成 outcome，绝不向聚合层抛异常。"""
        started = time.monotonic()
        page = max(1, int(page))
        cache_key = (channel.name, query.cache_key, page)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return SearchOutcome(
                channel=channel, page=cached, elapsed=time.monotonic() - started
            )

        timeout = max(1, int(getattr(self.settings, "search_timeout", 10)))
        auto_proxy = bool(getattr(self.settings, "search_auto_proxy", True))
        proxy = (getattr(self.settings, "proxy", "") or "").strip()
        retry_timeout = max(
            1, int(getattr(self.settings, "search_auto_proxy_timeout", 15))
        )
        limit = SEARCH_UPSTREAM_FETCH_LIMIT
        lock = self._locks.setdefault(channel.name, asyncio.Lock())

        async def execute() -> SearchPage:
            # 锁也包在超时里：上一个同渠道搜索卡住时，后来者不会额外再等一个完整超时
            async with lock:
                # 等锁期间可能已有人搜过同一关键词，拿到锁后先复查缓存
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return cached
                return await channel.search(query, limit=limit, page=page)

        hint = getattr(channel, "search_timeout_hint", "")
        hint_suffix = f"（{hint}）" if hint else ""
        try:
            result = await asyncio.wait_for(execute(), timeout=float(timeout))
        except asyncio.TimeoutError:
            logger.warning(
                f"[{PLUGIN_NAME}] {channel.display_name} 搜索超时（{timeout}s）：{query.raw}"
            )
            if not auto_proxy or not proxy:
                return self._timeout_outcome(
                    channel, started, timeout, hint_suffix
                )
            logger.warning(
                f"[{PLUGIN_NAME}] {channel.display_name} 搜索超时，"
                f"自动用代理重试（{retry_timeout}s）：{query.raw}"
            )
            try:
                with search_proxy_override(proxy):
                    result = await asyncio.wait_for(
                        execute(), timeout=float(retry_timeout)
                    )
            except asyncio.TimeoutError:
                # 代理重试刚跑过并失败：这里不能再附「去打开自动代理重试」那句提示
                return self._timeout_outcome(
                    channel,
                    started,
                    timeout,
                    "",
                    retry_timeout=retry_timeout,
                )
            except SearchUnsupportedError as exc:
                return SearchOutcome(
                    channel=channel,
                    timed_out=True,
                    error=f"自动代理重试失败：{exc}",
                    elapsed=time.monotonic() - started,
                )
            except PluginError as exc:
                return SearchOutcome(
                    channel=channel,
                    timed_out=True,
                    error=f"自动代理重试失败：{exc}",
                    elapsed=time.monotonic() - started,
                )
            except Exception as exc:  # 兜底：自动代理重试也不能拖垮整次搜索
                logger.error(
                    f"[{PLUGIN_NAME}] {channel.display_name} 自动代理重试失败：{exc}"
                )
                return SearchOutcome(
                    channel=channel,
                    timed_out=True,
                    error="代理重试出错了，稍后再试",
                    elapsed=time.monotonic() - started,
                )
            logger.info(
                f"[{PLUGIN_NAME}] {channel.display_name} 自动代理重试成功"
                f"（{time.monotonic() - started:.1f}s）：{query.raw}"
            )
            result.note = self._append_note(result.note, "搜索超时后已用代理重试")
        except SearchUnsupportedError as exc:
            return SearchOutcome(
                channel=channel,
                error=str(exc),
                elapsed=time.monotonic() - started,
            )
        except PluginError as exc:
            return SearchOutcome(
                channel=channel,
                error=str(exc),
                elapsed=time.monotonic() - started,
            )
        except Exception as exc:  # 兜底：单个渠道的未预期异常不能拖垮整次搜索
            logger.error(
                f"[{PLUGIN_NAME}] {channel.display_name} 搜索失败：{exc}"
            )
            return SearchOutcome(
                channel=channel,
                error="搜索出错了，稍后再试",
                elapsed=time.monotonic() - started,
            )

        self._cache_put(cache_key, result)
        return SearchOutcome(
            channel=channel, page=result, elapsed=time.monotonic() - started
        )

    async def _fill_page_counts(
        self, channel: BaseChannel, items: list[SearchItem], budget: float
    ) -> None:
        """给缺页数的条目补一次详情；到点就收手，补不到的那一行少一个页数。

        只在展示前补「马上要发出去的这几条」，不补整页缓冲：补页数是为了一眼看清
        这本有多长，翻到下一页时再补下一页的就够了，没必要替用户把后面几十条也查一遍。
        补数失败（站点改版、被风控、超时）只影响这一行，绝不把搜索本身变成失败。
        """
        targets = [item for item in items if item.page_count <= 0]
        if not targets or not channel.supports_page_count:
            return
        try:
            await asyncio.wait_for(
                channel.fill_page_counts(targets), timeout=max(1.0, budget)
            )
        except asyncio.TimeoutError:
            logger.info(
                f"[{PLUGIN_NAME}] {channel.display_name} 补页数超过 {budget:.0f} 秒，"
                "未补到的条目按「页数未知」展示"
            )
        except Exception as exc:  # 补数据失败只影响这一行，不能让搜索整体失败
            logger.warning(
                f"[{PLUGIN_NAME}] {channel.display_name} 补页数失败（已忽略）：{exc}"
            )

    def _page_count_budget(self) -> float:
        """补页数的总时限：比单渠道搜索超时小一档，别把「搜索」拖成「搜索 + 补数」。"""
        timeout = max(1, int(getattr(self.settings, "search_timeout", 10)))
        return float(max(2, min(SEARCH_PAGE_COUNT_BUDGET, timeout - 2)))

    async def _fill_visible_page_counts(self, session: _SearchSession) -> None:
        """给**马上要发的这一页**补页数；每个渠道各自一个总时限，互不拖累。

        只补这一页、不补整页缓冲：补页数是为了让人一眼看清这本有多长，翻到下一页时
        再补下一页的就够了。补数走渠道自己的实现，失败只让那一行少一个页数。
        """
        size = self._page_size(session)
        start = (session.page - 1) * size
        visible = session.entries[start : session.page * size]
        if not visible:
            return
        budget = self._page_count_budget()
        by_channel: dict[str, list[SearchItem]] = {}
        for channel_name, item in visible:
            if item.page_count > 0:
                continue
            by_channel.setdefault(channel_name, []).append(item)
        if not by_channel:
            return
        await asyncio.gather(
            *(
                self._fill_page_counts(self.channels[name], items, budget)
                for name, items in by_channel.items()
                if name in self.channels
            )
        )

    def _timeout_outcome(
        self,
        channel: BaseChannel,
        started: float,
        timeout: int,
        hint_suffix: str,
        *,
        retry_timeout: int = 0,
    ) -> SearchOutcome:
        if retry_timeout:
            message = f"直连 {timeout} 秒没响应，代理重试 {retry_timeout} 秒也没成"
        else:
            message = f"{timeout} 秒没响应"
        return SearchOutcome(
            channel=channel,
            timed_out=True,
            error=f"{message}{hint_suffix}",
            elapsed=time.monotonic() - started,
        )

    @staticmethod
    def _append_note(note: str, extra: str) -> str:
        return f"{note}；{extra}" if note else extra

    async def search_all(
        self,
        query: SearchQuery,
        on_progress: SearchProgressCallback | None = None,
    ) -> list[SearchOutcome]:
        """并发搜所有可用渠道的上游第一页；每个渠道各自超时，互不阻塞。

        ``on_progress`` 在每个渠道结束时收到（已完成数, 渠道总数），供命令层做文本进度；
        进度上报失败只记 debug，不能拖慢或中断搜索本身。
        """
        channels = self.searchable()
        if not channels:
            raise SearchUnsupportedError(
                "当前没有支持搜索的渠道；可以先用 /comic site 到站内搜作品、找 ID"
            )
        total = len(channels)
        outcomes: list[SearchOutcome | None] = [None] * total
        done = 0

        async def run(index: int, channel: BaseChannel) -> None:
            nonlocal done
            outcomes[index] = await self.search_one(channel, query)
            if on_progress is None:
                return
            done += 1
            try:
                await on_progress(done, total)
            except Exception as exc:  # 进度只是锦上添花，不能让它拖垮搜索
                logger.debug(f"[{PLUGIN_NAME}] 搜索进度上报失败（忽略）: {exc}")

        await asyncio.gather(*(run(i, channel) for i, channel in enumerate(channels)))
        return [outcome for outcome in outcomes if outcome is not None]

    # ---- 缓存 ----
    def _cache_get(self, key: tuple[str, str, int]) -> SearchPage | None:
        ttl = max(0, int(getattr(self.settings, "search_cache_ttl", 0)))
        entry = self._cache.get(key)
        if entry is None or ttl <= 0:
            return None
        if time.monotonic() - entry.stored_at > ttl:
            self._cache.pop(key, None)
            return None
        return entry.page

    def _cache_put(self, key: tuple[str, str, int], page: SearchPage) -> None:
        ttl = max(0, int(getattr(self.settings, "search_cache_ttl", 0)))
        if ttl <= 0:
            return
        self._cache[key] = _CacheEntry(stored_at=time.monotonic(), page=page)
        if len(self._cache) > SEARCH_CACHE_MAX_ENTRIES:
            # 简单淘汰：字典按写入顺序，丢掉最早的四分之一
            drop = len(self._cache) - SEARCH_CACHE_MAX_ENTRIES
            for stale in list(self._cache)[: max(drop, 1)]:
                self._cache.pop(stale, None)

    # ---- 翻页与序号下载 ----
    def _page_size(self, session: _SearchSession) -> int:
        """当前会话每页展示多少条：单渠道与全渠道用各自的配置。"""
        if session.aggregate:
            return max(1, int(getattr(self.settings, "search_aggregate_limit", 8)))
        return max(1, int(getattr(self.settings, "search_page_size", 5)))

    def _build_session(
        self,
        query: SearchQuery,
        aggregate: bool,
        pages: list[tuple[BaseChannel, SearchPage]],
    ) -> _SearchSession | None:
        usable = [
            (channel, page)
            for channel, page in pages
            if page is not None and page.items
        ]
        if not usable:
            return None
        order = [channel.name for channel, _ in usable]
        return _SearchSession(
            stored_at=time.monotonic(),
            query=query,
            aggregate=aggregate,
            order=order,
            buffers={channel.name: list(page.items) for channel, page in usable},
            consumed={channel.name: 0 for channel, _ in usable},
            upstream_pages={channel.name: 1 for channel, _ in usable},
            has_more={channel.name: bool(page.has_more) for channel, page in usable},
            totals={channel.name: page.total for channel, page in usable},
        )

    def _store_session(self, session_id: str, session: _SearchSession) -> None:
        if not session_id:
            return
        self._sessions[session_id] = session
        self._prune_sessions()

    def _drop_session(self, session_id: str) -> None:
        if session_id:
            self._sessions.pop(session_id, None)

    def _prune_sessions(self) -> None:
        """会话数量不可控：超限时先清过期记录，仍超限就丢最早的那批。"""
        if len(self._sessions) <= SEARCH_RESULT_MAX_SESSIONS:
            return
        cutoff = time.monotonic() - SEARCH_RESULT_TTL
        for key, session in list(self._sessions.items()):
            if session.stored_at < cutoff:
                self._sessions.pop(key, None)
        overflow = len(self._sessions) - SEARCH_RESULT_MAX_SESSIONS
        if overflow > 0:
            oldest = sorted(
                self._sessions, key=lambda key: self._sessions[key].stored_at
            )[:overflow]
            for key in oldest:
                self._sessions.pop(key, None)

    def _emit_available(self, session: _SearchSession, target: int) -> None:
        """只从已缓冲的结果里按渠道轮流补条目，不发请求。

        一次补一整轮（每个还有未消费条目的渠道各取一条），保证轮流展示；轮次可能
        略微超过 ``target``，多出来的条目留给下一页，不会重复。
        """
        while len(session.entries) < target:
            progressed = False
            for name in session.order:
                items = session.buffers.get(name, [])
                position = session.consumed.get(name, 0)
                if position < len(items):
                    session.entries.append((name, items[position]))
                    session.consumed[name] = position + 1
                    progressed = True
            if not progressed:
                return

    async def _fetch_more(
        self, session: _SearchSession, on_fetch: SearchFetchCallback | None = None
    ) -> None:
        """给缓冲已消费完且上游还有下一页的渠道各取下一条上游页。

        ``on_fetch`` 只在确实要打上游时通知一次（翻页多半直接用本地缓冲），
        命令层可以借此提示「正在取下一页」；通知失败不影响翻页。
        """
        targets = [
            self.channels[name]
            for name in session.order
            if name in self.channels
            and session.has_more.get(name)
            and session.consumed.get(name, 0) >= len(session.buffers.get(name, []))
        ]
        if not targets:
            return
        if on_fetch is not None:
            try:
                await on_fetch()
            except Exception as exc:  # 进度提示只是锦上添花
                logger.debug(f"[{PLUGIN_NAME}] 翻页进度上报失败（忽略）: {exc}")
        next_pages = {
            channel.name: session.upstream_pages.get(channel.name, 1) + 1
            for channel in targets
        }
        outcomes = await asyncio.gather(
            *(
                self.search_one(
                    channel, session.query, page=next_pages[channel.name]
                )
                for channel in targets
            )
        )
        for channel, outcome in zip(targets, outcomes):
            name = channel.name
            if outcome.page is None or not outcome.page.items:
                session.has_more[name] = False
                if outcome.error:
                    logger.warning(
                        f"[{PLUGIN_NAME}] {channel.display_name} 翻页失败，"
                        f"已停止该渠道的后续页：{outcome.error}"
                    )
                continue
            session.buffers[name].extend(outcome.page.items)
            session.upstream_pages[name] = next_pages[name]
            session.has_more[name] = bool(outcome.page.has_more)

    async def _ensure_entries(
        self,
        session: _SearchSession,
        target: int,
        on_fetch: SearchFetchCallback | None = None,
    ) -> None:
        """补到 ``target`` 条：先吃本地缓冲，不够再按需取上游下一页。"""
        self._emit_available(session, target)
        notified = False
        while len(session.entries) < target:
            if not any(
                session.has_more.get(name)
                and session.consumed.get(name, 0)
                >= len(session.buffers.get(name, []))
                for name in session.order
            ):
                return
            if on_fetch is not None and not notified:
                notified = True
                await self._fetch_more(session, on_fetch)
            else:
                await self._fetch_more(session)
            self._emit_available(session, target)

    def _has_next(self, session: _SearchSession) -> bool:
        if any(session.has_more.get(name) for name in session.order):
            return True
        return any(
            session.consumed.get(name, 0) < len(session.buffers.get(name, []))
            for name in session.order
        )

    def _nav_command(self, session: _SearchSession) -> str:
        if not session.aggregate and session.order:
            channel = self.channels.get(session.order[0])
            if channel is not None:
                return f"/{channel.display_command}"
        return "/comic"

    async def turn_page(
        self,
        session_id: str,
        step: int,
        on_fetch: SearchFetchCallback | None = None,
    ) -> str | None:
        """翻页：返回新的结果文案；没有可翻的搜索时返回 None，边界单独给文案。"""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if time.monotonic() - session.stored_at > SEARCH_RESULT_TTL:
            self._sessions.pop(session_id, None)
            return None

        target = session.page + step
        if target < 1:
            return "📄 已经是第一页了"
        size = self._page_size(session)
        if step > 0:
            await self._ensure_entries(session, target * size, on_fetch)
        if (target - 1) * size >= len(session.entries):
            return f"📄 没有更多结果了（第 {session.page} 页已是最后一页）"

        session.page = target
        session.stored_at = time.monotonic()
        await self._fill_visible_page_counts(session)
        return self._render_session(session)

    def preview_entries(
        self, session_id: str, limit: int
    ) -> list[tuple[str, "SearchItem"]]:
        """按展示顺序取最近一次列表的前 N 条，供 AI 工具回话；不改变会话状态。"""
        session = self._sessions.get(session_id)
        if session is None:
            return []
        if time.monotonic() - session.stored_at > SEARCH_RESULT_TTL:
            self._sessions.pop(session_id, None)
            return []
        return list(session.entries[: max(1, int(limit))])

    def resolve_index(
        self, session_id: str, token: str
    ) -> tuple[BaseChannel, str] | None:
        """把序号还原成当前搜索会话里的（渠道, 规范 ID）；过期/越界/渠道停用时返回 None。"""
        if not session_id or not token.isdigit():
            return None
        index = int(token)
        if index < 1:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if time.monotonic() - session.stored_at > SEARCH_RESULT_TTL:
            self._sessions.pop(session_id, None)
            return None
        self._emit_available(session, index)
        if index > len(session.entries):
            return None
        channel_name, item = session.entries[index - 1]
        channel = self.channels.get(channel_name)
        if channel is None or not channel.enabled:
            return None
        return channel, str(item.comic_id)

    def remember_items(
        self,
        session_id: str,
        items: list[SearchItem],
        *,
        query_text: str = "",
        mapping_scope: str = "search",
    ) -> bool:
        """把一次外部列表（如搜图命中）登记成本会话「最近一次搜索结果」。

        搜图的命中已经是「渠道 + 规范 ID」，与关键词搜索的结果同构，所以不必另造一套
        序号体系：登记成一次单页搜索会话，回序号下载与序号过期提示都能照旧复用。

        Args:
            session_id: 会话标识（与关键词搜索同一套）。
            items: 按展示顺序排列的命中，每条必须带可用的渠道名与规范 ID。
            query_text: 记账用的关键词文本，只影响会话元信息与提示文案。
            mapping_scope: 列表的标题映射范围；搜图复用翻页时保持搜图设置。

        Returns:
            是否登记成功；会话为空或条目为空时返回 False。
        """
        if not session_id or not items:
            return False
        by_channel: dict[str, list[SearchItem]] = {}
        for item in items:
            by_channel.setdefault(item.channel, []).append(item)
        pages: list[tuple[BaseChannel, SearchPage]] = []
        for name, group in by_channel.items():
            channel = self.channels.get(name)
            if channel is None or not channel.enabled:
                continue
            pages.append(
                (
                    channel,
                    SearchPage(
                        channel=name,
                        keyword=query_text,
                        items=list(group),
                        total=len(group),
                        has_more=False,
                    ),
                )
            )
        if not pages:
            return False
        session = self._build_session(
            SearchQuery(raw=query_text, keyword=query_text), aggregate=True, pages=pages
        )
        if session is None:
            return False
        session.mapping_scope = mapping_scope
        self._store_session(session_id, session)
        self._searched_at[session_id] = time.monotonic()
        return True

    def index_hint(
        self, session_id: str, token: str, command: str = "comic"
    ) -> str | None:
        """纯数字没能当成序号时，给一句人话解释；不属于「序号语境」时返回 None。

        只解释两种情况：数字还在序号体量内（≤ ``SEARCH_INDEX_HINT_MAX``）却超出本次
        展示的条数，以及搜索结果已过期。作品 ID 的量级（六位以上数字、`gid-token`、
        24 位 ObjectId）一律返回 None，继续按 ID 解析，不会被这条提示拦下。
        """
        if not session_id or not token.isdigit():
            return None
        index = int(token)
        if not 1 <= index <= SEARCH_INDEX_HINT_MAX:
            return None

        session = self._sessions.get(session_id)
        if session is not None:
            if index <= len(session.entries):
                return None
            # 「下一页」单独发不成立：插件只认命令，所以这里必须拼出真命令
            more = (
                f"发 /{command} 下一页 继续看"
                if self._has_next(session)
                else "换个关键词再搜一次"
            )
            return (
                f"❌ 本次搜索只显示到 {len(session.entries)} 条，"
                f"序号 {index} 超出范围：{more}"
            )

        searched = self._searched_at.get(session_id)
        if searched is None:
            return None
        if time.monotonic() - searched <= SEARCH_RESULT_TTL:
            # 搜过但没留下结果（没命中或失败）：让渠道按 ID 再给一次自己的说法
            return None
        minutes = max(1, round(SEARCH_RESULT_TTL / 60))
        return (
            f"❌ 搜索结果已过期（{minutes} 分钟内有效），"
            f"请重新 /{command} sou <关键词> 再回序号"
        )

    # ---- 渲染 ----
    async def render_one(
        self, outcome: SearchOutcome, query: SearchQuery, session_id: str = ""
    ) -> str:
        """只搜一个渠道时的结果文案；失败也直接给出原因，不吞掉。"""
        channel = outcome.channel
        if outcome.error:
            self._drop_session(session_id)
            if outcome.timed_out:
                return f"❌ {channel.display_name} 搜索超时：{outcome.error}"
            # 渠道自己的文案已经说清是哪一步失败，这里只补渠道名，不再叠一层「搜索失败」
            return f"❌ {channel.display_name}：{outcome.error}"
        page = outcome.page
        if page is None or page.empty:
            self._drop_session(session_id)
            lines = [self._empty_head(query, channel.display_name), "换个关键词再搜一次"]
            if page is not None and page.note:
                lines.append(f"ℹ️ {page.note}")
            return "\n".join(lines)

        session = self._build_session(query, False, [(channel, page)])
        if session is None:
            self._drop_session(session_id)
            return self._empty_head(query, channel.display_name)
        self._store_session(session_id, session)
        # 第一页也要补满：上游一页可能比展示页小，不补会把后面的条目挤到翻页之外
        await self._ensure_entries(session, self._page_size(session))
        await self._fill_visible_page_counts(session)
        return self._render_session(session, extra=self._note_lines([outcome]))

    async def render_all(
        self, outcomes: list[SearchOutcome], query: SearchQuery, session_id: str = ""
    ) -> str:
        """全渠道搜索结果：按渠道轮流取，避免第一个渠道占满整条消息。"""
        buckets = [
            (outcome.channel, outcome.page)
            for outcome in outcomes
            if outcome.page is not None and outcome.page.items
        ]
        extra = "\n".join(
            part
            for part in (self._failure_lines(outcomes), self._note_lines(outcomes))
            if part
        )
        session = self._build_session(query, True, buckets) if buckets else None
        if session is None:
            self._drop_session(session_id)
            lines = [
                self._empty_head(query, ""),
                "没有渠道返回结果：换个关键词再搜一次",
            ]
            if extra:
                lines.append(extra)
            return self._bounded("\n".join(lines))
        self._store_session(session_id, session)
        await self._ensure_entries(session, self._page_size(session))
        await self._fill_visible_page_counts(session)
        return self._render_session(session, extra=extra)

    @staticmethod
    def _empty_head(query: SearchQuery, channel_name: str) -> str:
        """空结果的抬头：全渠道与单渠道只差渠道名。"""
        if channel_name:
            return f"🔎 {channel_name} 没有找到「{query.raw}」的结果"
        return f"🔎 全渠道搜索「{query.raw}」"

    def _render_session(self, session: _SearchSession, extra: str = "") -> str:
        size = self._page_size(session)
        target = session.page * size
        self._emit_available(session, target)
        start = (session.page - 1) * size
        visible = session.entries[start:target]

        title = self._session_title(session)
        if session.page > 1:
            title += f"（第 {session.page} 页）"
        lines = [title, ""]
        for offset, (channel_name, item) in enumerate(visible):
            channel = self.channels.get(channel_name)
            if offset:
                # 一条两行、条目之间空一行：否则 ID 行会贴在下一本的标题下面
                lines.append("")
            lines.extend(
                self._format_item(
                    start + offset + 1,
                    item,
                    channel,
                    show_channel=session.aggregate,
                    mapping_scope=session.mapping_scope,
                )
            )
        if extra:
            lines.append("")
            lines.append(extra)
        footer = self._session_footer(session)
        if footer:
            lines.append("")
            lines.append(footer)
        lines.append("")
        lines.append(self._download_hint(session, start + 1))
        nav = self._nav_hint(session)
        if nav:
            lines.append(nav)
        return self._bounded("\n".join(lines))

    def _session_title(self, session: _SearchSession) -> str:
        if session.aggregate:
            return f"🔎 全渠道搜索「{session.query.raw}」"
        channel = self.channels.get(session.order[0]) if session.order else None
        name = channel.display_name if channel else (session.order[0] if session.order else "")
        return f"🔎 {name} 搜索「{session.query.raw}」"

    def _session_footer(self, session: _SearchSession) -> str:
        """页脚只补一条「结果量」：页码在标题里，耗时对「挑一个下载」没有帮助。"""
        # 聚合搜索各渠道的条数不构成一个有意义的「共约」：那是轮流取样的上限
        if session.aggregate or not session.order:
            return ""
        total = session.totals.get(session.order[0])
        return f"共约 {total} 条" if total else ""

    def _download_hint(self, session: _SearchSession, first_index: int) -> str:
        return f"下载：回序号，如 {self._nav_command(session)} {first_index}"

    def _nav_hint(self, session: _SearchSession) -> str:
        command = self._nav_command(session)
        parts: list[str] = []
        if session.page > 1:
            parts.append(f"{command} 上一页")
        if self._has_next(session):
            parts.append(f"{command} 下一页")
        return f"翻页：{' · '.join(parts)}" if parts else ""

    def _format_item(
        self,
        index: int,
        item: SearchItem,
        channel: BaseChannel | None,
        show_channel: bool,
        mapping_scope: str = "search",
    ) -> list[str]:
        raw_title = str(getattr(item, "title", "")) or str(
            getattr(item, "display_title", "")
        )
        title = self._clip(
            map_title(raw_title, self.settings, mapping_scope), _TITLE_LIMIT
        )
        if not title:
            title = f"{channel.display_name if channel else item.channel} 作品"
        author = self._clip(
            map_title(getattr(item, "author", ""), self.settings, mapping_scope),
            _AUTHOR_LIMIT,
        )
        tag = ""
        if show_channel:
            name = channel.display_name if channel else item.channel
            tag = f"[{name}] "
        mark = f" · {AI_MARK_BADGE}" if has_ai_mark(raw_title) else ""
        page_count = int(getattr(item, "page_count", 0) or 0)
        return render_item(
            index,
            title,
            tag=tag,
            author=author,
            comic_id=str(getattr(item, "comic_id", "")),
            page_count=page_count,
            # 体积跟在页数后面：两者是同一个判断（「这本多大」）的两个刻度。
            # 搜索接口只给页数，所以这里一律是估算，统一带「约」
            size_text=size_text_for(item.channel, page_count, self.settings),
            mark=mark,
        )

    @staticmethod
    def _note_lines(outcomes: list[SearchOutcome]) -> str:
        """把各渠道的降级说明按文案分组，避免同一句话重复四遍。"""
        grouped: dict[str, list[str]] = {}
        for outcome in outcomes:
            page = outcome.page
            if page is None or not page.note:
                continue
            grouped.setdefault(page.note, []).append(outcome.channel.display_name)
        return "\n".join(
            f"ℹ️ {'、'.join(names)}：{note}" for note, names in grouped.items()
        )

    @staticmethod
    def _failure_lines(outcomes: list[SearchOutcome]) -> str:
        failures = [outcome for outcome in outcomes if outcome.error]
        if not failures:
            return ""
        return "\n".join(
            (
                f"⚠️ {outcome.channel.display_name} 搜索超时：{outcome.error}"
                if outcome.timed_out
                else f"⚠️ {outcome.channel.display_name}：{outcome.error}"
            )
            for outcome in failures
        )

    @staticmethod
    def _clip(raw: str, limit: int) -> str:
        """压平换行/控制字符并截断：上游标题里常有整段换行与多余空白。"""
        text = _WHITESPACE.sub(" ", (raw or "").strip())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    @staticmethod
    def _bounded(text: str) -> str:
        """超长时截掉中间的结果行，保住标题与结尾的下载/翻页提示。

        按整条截：条目是「标题行 + ID 行」两行，只留下标题行的那一条等于让用户看到
        一本抄不出 ID 的作品。
        """
        return truncate_keep_tail(
            text,
            SEARCH_MAX_TEXT_CHARS,
            "…（结果过长，已截断）",
            starts_group=starts_item,
        )
