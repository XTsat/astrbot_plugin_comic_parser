"""漫画下载器 —— 多渠道按 ID 下载整本漫画 / 在聊天里搜索，统一打包发送，支持密码加密。

命令层只做四件事：准入判断、渠道选择、进度转发、结果发送；搜索另走一条轻量链路，
真正的下载在渠道里，打包与加密在 `core/packer.py`（上层统一）。
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import json
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import (
    AstrMessageEvent,
    MessageChain,
    MessageEventResult,
    filter,
)
from astrbot.api.star import Context, Star, StarTools, register
try:  # 插件视图 Web API 是可选能力：老版本没有这个模块也要能正常加载插件
    from astrbot.api import web as plugin_web
except ImportError:  # pragma: no cover - 只在老版本 AstrBot 上走到
    plugin_web = None

from .core import (
    AccessGuard,
    CardResult,
    CoverResult,
    CoverService,
    DownloadOutcome,
    DownloadStats,
    DownloadTask,
    GroupFileResult,
    GroupFileUploader,
    IdBlacklist,
    ProgressState,
    ModelWeights,
    OUTCOME_FAIL,
    OUTCOME_OK,
    OUTCOME_PAUSED,
    PanelService,
    PendingDownloads,
    PreparedDownload,
    RankingCardRenderer,
    RankingService,
    SearchService,
    active_work_dirs,
    check_health,
    known_channel_names,
    probe_channel,
    render_selfcheck,
    selfcheck_channels,
    split_target_args,
    cleanup_temp,
    create_detector,
    ensure_onnxruntime,
    build_channels,
    command_map,
    describe_channels,
    describe_websites,
    resolve_link,
)
from .core.channels.jmcomic.deps import (
    ensure_jmcomic,
    jmcomic_installed,
)
from .core.deps_guard import (
    MissingDependency,
    ensure_dependencies,
    missing_dependencies,
)
from .core.channel import (
    INTERRUPT_RELOAD,
    BaseChannel,
    CancelToken,
    ProgressCallback,
)
from .core.domain_race import CACHE as DOMAIN_RACE_CACHE
from .core.estimate import refine_with_samples, size_line
from .core.image_search import (
    ImageSearchClient,
    ImageSearchError,
    ImageSearchHit,
    collect_image_refs,
    has_image_ref,
    normalize_hits,
    render_report,
    resolve_image_bytes,
    select_hits,
)
from .core.image_search.constants import (
    IMAGE_NORMAL_WORDS,
    IMAGE_SEARCH_WORDS,
    IMAGE_STRICT_WORDS,
)
from .core.packer import Packer
from .core.ranking import RankingResult, board_label, parse_board
from .domain import (
    ChapterError,
    ChapterSpec,
    CoverCensorError,
    DownloadCancelled,
    DownloadPaused,
    PanelError,
    PluginError,
    PluginSettings,
    SearchItem,
    SearchQueryError,
)
from .domain.constants import (
    CHAPTER_TITLE_LIMIT,
    CLEAN_WORDS,
    HEALTH_WORDS,
    STATS_WORDS,
    PACK_FORMAT_ALIASES,
    PACK_FORMATS,
    PLUGIN_AUTHOR,
    PLUGIN_DESC,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_REPO,
    PLUGIN_VERSION,
    LLM_DOWNLOAD_NEGATIONS,
    LLM_DOWNLOAD_WORDS,
    LLM_TOOL_NAMES,
    PROGRESS_MIN_INTERVAL,
    PROGRESS_REACTIONS,
    PROGRESS_STALL_INTERVAL,
    LAST_REQUEST_FILENAME,
    STATS_FILENAME,
    LAST_REQUEST_KEEP,
    LAST_REQUEST_LIMIT,
    PROGRESS_STEP_PERCENT,
    RESUME_DIRNAME,
    RETRY_WORDS,
    HELP_WORDS,
    INFO_TAG_LIMIT,
    DEFAULT_ID_BLACKLIST_MESSAGE,
    ID_BLACKLIST_ACTION_COVER,
    ID_BLACKLIST_ACTION_DOWNLOAD,
    ID_BLACKLIST_ACTION_INFO,
    ID_BLACKLIST_MESSAGE_LABELS,
    SITE_WORDS,
    STATUS_WORDS,
    SEARCH_MAX_KEYWORD_LENGTH,
    SEARCH_NEXT_WORDS,
    SEARCH_PREV_WORDS,
    SEARCH_RESULT_TTL,
    RANKING_BOARDS,
    RANKING_WORDS,
    SEARCH_WORDS,
    STOP_ALL_WORDS,
    STOP_WORDS,
    PANEL_MAX_UPLOAD_BYTES,
    PANEL_MODEL_UPLOAD_MAX_BYTES,
)
from .utils import (
    cjk_available,
    describe_pack_format,
    format_size,
    split_chapter_directive,
    split_pack_format,
)
from .utils.pack_format import split_cover_word, split_info_word

# 贴表情（set_msg_emoji_like）与群文件上传（upload_group_file）都只有 OneBot(CQHTTP) 协议端提供
_ONEBOT_PLATFORMS = frozenset({"aiocqhttp"})
# 文本进度的回包上限：协议端连回包都不给时不能干等（aiocqhttp 会等满 180 秒），
# 超了就跳过这一条，下载照常往下走
_SEND_TIMEOUT = 5.0
_REACTION_TIMEOUT = 5.0


@dataclass(slots=True)
class _RunningTask:
    """正在跑（或正在排队）的下载在命令层的镜像。

    排队提示靠它说清「前面那本下到哪了」，`/comic stop` 靠它找到该取消谁。
    """

    label: str
    session_id: str
    cancel: CancelToken
    state: ProgressState | None = field(default=None)
    # 抢到并发名额才算真在跑；在此之前都是排队，状态查询与排队提示都靠它区分
    started: bool = False
    cancelled: bool = False


@dataclass(slots=True)
class _TailDirectives:
    """一条下载命令末尾的「只这一次」选项：格式 / 只看封面 / 只看信息 / 章节范围。"""

    text: str
    pack_format: str | None = None
    cover_only: bool = False
    info_only: bool = False
    chapters: ChapterSpec | None = None
    # 只写了「章节」没写范围：意思是「先列出章节目录」
    want_chapters: bool = False


@dataclass(slots=True)
class _LastRequest:
    """本会话的一条下载记录，`/comic retry` 用它原样重放。

    存的是**规范化之后的 ID**：搜索序号会过期、作品链接可能带分享尾巴，重放时再解析一遍
    只会多出失败点，不如记已经能直接下手的那个值。
    """

    command: str  # 渠道命令名（不带斜杠）
    comic_id: str
    pack_format: str | None = None
    # 那次指定的章节范围（如 `1-20`）：重放时要按同样的范围接着下，不能悄悄变成整本
    chapters: str | None = None


def _parse_last_request(item: object) -> _LastRequest | None:
    """把存盘的一条记录还原成 `_LastRequest`；字段缺失或类型不对就丢弃这一条。"""
    if not isinstance(item, dict):
        return None
    command = item.get("command")
    comic_id = item.get("comic_id")
    if not isinstance(command, str) or not isinstance(comic_id, str):
        return None
    pack_format = item.get("pack_format")
    chapters = item.get("chapters")
    return _LastRequest(
        command=command,
        comic_id=comic_id,
        pack_format=pack_format if isinstance(pack_format, str) else None,
        chapters=chapters if isinstance(chapters, str) else None,
    )


def _parse_tail_directives(
    text: str,
    *,
    pack_format: str | None = None,
    cover_only: bool = False,
    info_only: bool = False,
    chapters: ChapterSpec | None = None,
) -> _TailDirectives:
    """把命令末尾的格式 / 封面 / 简介 / 章节词一次切干净（顺序随意）。

    这几个词都写在末尾，但用户敲的顺序不固定（`/jm 123 pdf 章节 1-20` 和
    `/jm 123 章节 1-20 pdf` 都有人写），所以反复切到不再变化为止：
    每轮只认「末尾且能对上词表」的那一个，切掉后下一轮的末尾又露出来。

    章节范围写坏了抛 `ChapterError`，调用方把消息直接回给用户。
    """
    directives = _TailDirectives(
        text=text,
        pack_format=pack_format,
        cover_only=cover_only,
        info_only=info_only,
        chapters=chapters,
    )
    while True:
        changed = False

        stripped, spec_text, want_list = split_chapter_directive(directives.text)
        if want_list:
            directives.text = stripped
            directives.want_chapters = True
            changed = True
        elif spec_text:
            directives.text = stripped
            directives.chapters = ChapterSpec.parse(spec_text)
            changed = True

        stripped, override = split_pack_format(directives.text)
        if override is not None:
            directives.text = stripped
            directives.pack_format = override
            changed = True

        stripped, cover = split_cover_word(directives.text)
        if cover:
            directives.text = stripped
            directives.cover_only = True
            changed = True

        stripped, info = split_info_word(directives.text)
        if info:
            directives.text = stripped
            directives.info_only = True
            changed = True

        if not changed:
            return directives


def _event_call_action(
    event: AstrMessageEvent,
) -> Callable[..., Awaitable[Any]] | None:
    """取协议端的 call_action；拿不到（非 OneBot 平台、反向 ws 未连接）时返回 None。"""
    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None) or getattr(
        getattr(bot, "api", None), "call_action", None
    )
    return call_action if callable(call_action) else None


def _session_tag(session_id: str) -> str:
    """会话的可读标签：取统一消息来源的末段（群号 / 用户号），取不到就回原串。"""
    tail = session_id.rsplit(":", 1)[-1] if session_id else ""
    return tail or "未知会话"


def _event_group_id(event: AstrMessageEvent) -> str:
    """消息发生的群号；私聊返回空串。"""
    try:
        value = event.get_group_id()
    except Exception as exc:  # 群文件是加分项，取不到群号就当私聊处理
        logger.debug(f"[{PLUGIN_NAME}] 取群号失败（忽略）: {exc}")
        return ""
    return str(value) if value else ""


def _quoted_bot_message(event: AstrMessageEvent, *, max_age: float) -> bool:
    """这条消息是不是「引用机器人自己刚发的消息」；不是引用回复时返回 False。

    「只回一个数字」的免命令写法只在引用机器人自己那条列表消息时才生效：群里别人
    随手打的数字、引用别人的消息都不算。取不到被引用消息的发送者（个别协议端不填
    这个字段）时按「不是」处理——宁可这条不认，也不要下错本子。
    """
    try:
        self_id = str(event.get_self_id() or "")
    except Exception as exc:  # 老事件对象没有这个方法时当作不是引用回复
        logger.debug(f"[{PLUGIN_NAME}] 取机器人自身 ID 失败（忽略）: {exc}")
        return False
    if not self_id:
        return False
    for comp in getattr(event.message_obj, "message", []) or []:
        if not isinstance(comp, Comp.Reply):
            continue
        sender = getattr(comp, "sender_id", None)
        if sender is None or str(sender) != self_id:
            continue
        # 引用的是很久以前的旧消息：那时的列表早过期了，别拿它当序号语境
        stamp = getattr(comp, "time", None)
        if isinstance(stamp, int) and stamp > 0 and time.time() - stamp > max_age:
            continue
        return True
    return False


async def set_progress_reaction(event: AstrMessageEvent, status: str) -> bool:
    """在触发命令的那条消息上贴表情，把「开始/完成/失败」压成一次轻量反馈。

    协议端不支持表情回应时返回 False；贴表情是锦上添花，失败只记账，不影响下载。
    """
    if event.get_platform_name() not in _ONEBOT_PLATFORMS:
        return False
    # 私聊一律不支持表情回应（协议端会直接拒绝），省掉这次注定失败的请求
    if getattr(event, "is_private_chat", lambda: False)():
        logger.debug(f"[{PLUGIN_NAME}] 私聊不支持表情回应，本次不贴表情")
        return False

    reaction = PROGRESS_REACTIONS.get(status)
    message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
    if reaction is None or message_id is None:
        return False
    emoji_id, emoji_type = reaction

    call_action = _event_call_action(event)
    if not callable(call_action):
        logger.debug(f"[{PLUGIN_NAME}] 协议端不支持 call_action，跳过进度贴表情")
        return False

    try:
        resp = await asyncio.wait_for(
            call_action(
                "set_msg_emoji_like",
                message_id=int(message_id),
                emoji_id=emoji_id,
                emoji_type=emoji_type,
                set=True,
            ),
            timeout=_REACTION_TIMEOUT,
        )
    except Exception as exc:  # 贴表情只是锦上添花
        logger.debug(f"[{PLUGIN_NAME}] 贴表情失败（不影响下载）: {exc}")
        return False

    # 有的协议端不抛异常，只在响应里标 failed
    if isinstance(resp, dict) and resp.get("status") == "failed":
        wording = resp.get("wording") or resp.get("retcode")
        logger.debug(f"[{PLUGIN_NAME}] 贴表情失败（不影响下载）: {wording}")
        return False
    return True


# ---- 定时撤回 ----

# 协议调用的等待上限：协议端掉线时 call_action 会一直挂着，撤回任务只会越积越多
_RECALL_TIMEOUT = 10.0
# 认「刚发出的那条消息」时往回看几条：末尾几条够用，又不会翻出一堆历史
_RECALL_HISTORY_COUNT = 5
# 刚发出的消息不会立刻进历史（实测：发送后第一次查 count=5 拿不到刚发的那条，
# 约 1.5 秒后才出现）。没认到就按这些间隔（秒）重问，首轮立刻问。
# 少了重试，第一次查询只会看到更早的消息，于是「撤掉旧消息、封面留着」。
_RECALL_LOOKUP_WAITS = (0.0, 1.5, 3.0)


def _as_message_id(value: object) -> str:
    """把候选值收成消息 id 字符串；不像 id（None、bool、空串、非数字）一律当没有。

    负数也是合法 id：NapCat / LLOneBot 这类协议端会给自己发出的消息分配负的
    message_id，delete_msg 照样认。按正负号筛会把这些消息全判成「没有 id」，
    撤回就永远不生效。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        return text if digits.isdigit() else ""
    return ""


def _recall_payload(resp: object) -> dict[str, Any]:
    """取协议端返回里真正装数据的那层：OneBot 统一套在 ``data`` 里。"""
    if not isinstance(resp, dict):
        return {}
    data = resp.get("data")
    return data if isinstance(data, dict) else resp


def extract_message_id(resp: object) -> str:
    """从 ``event.send`` / ``call_action`` 的返回里抠出消息 id；抠不到返回空串。

    形状并不统一：OneBot 是 ``{"message_id": 123}``，有的实现再套一层 ``data``，AstrBot
    也可能把平台对象原样交回来。撤回只认这一个 id，所以逐个形状都试一遍。
    """
    # 只往下找两层就收手：写成「再递归一层」会在没有消息 id 的对象上死循环
    # （没有 data 的对象 → None，再看 None 的 data 又是 None，栈就这么被撑爆）
    for _ in range(3):
        if isinstance(resp, dict):
            for holder in (resp, resp.get("data")):
                if isinstance(holder, dict):
                    for key in ("message_id", "msg_id"):
                        found = _as_message_id(holder.get(key))
                        if found:
                            return found
            resp = resp.get("data")
            continue
        for attr in ("message_id", "msg_id"):
            found = _as_message_id(getattr(resp, attr, None))
            if found:
                return found
        resp = getattr(resp, "data", None)
    return ""


def _message_images(item: dict[str, Any]) -> list[str]:
    """取一条历史消息里的图片标识：文件名（协议端给的是内容 md5）与 URL 都收进来。

    只为了「确认这条是不是我刚发的那张图」——图片段不一定带文件名，所以两种都留着，
    调用方拿本地文件的 md5 去比对任意一个命中即可。
    """
    marks: list[str] = []
    segments = item.get("message")
    if isinstance(segments, list):
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            if str(segment.get("type") or "") != "image":
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            for key in ("file", "path", "url"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    marks.append(value.strip())
    return marks


def _message_matches_image(item: dict[str, Any], fingerprint: str) -> bool:
    """这条历史消息是不是我刚发出去的那张图：按内容 md5 认。

    ``fingerprint`` 是本地封面文件的 md5。QQ 的图片段 ``file`` 字段就是服务端算好的
    内容 md5（``e27c5e66...jpg``），所以比字符串前缀即可，不必再下载比对。拿不到
    指纹（读文件失败）时返回 False——认不准就不撤回，总好过撤掉别人的消息。
    """
    if not fingerprint:
        return False
    for mark in _message_images(item):
        if fingerprint in mark.lower():
            return True
    return False


def image_fingerprint(path: Path) -> str:
    """算出本地图片的 md5：协议端给图片算的 ``file`` 名就是这个值。"""
    try:
        digest = hashlib.md5()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest().lower()
    except OSError as exc:
        logger.debug(f"[{PLUGIN_NAME}] 定时撤回：算不出封面指纹，跳过: {exc}")
        return ""


async def find_latest_self_message(
    call_action: Callable[..., Awaitable[Any]],
    *,
    group_id: str,
    user_id: str,
    fingerprint: str = "",
) -> str:
    """从会话历史里认出「刚发的那一条」，返回它的消息 id。

    ``event.send`` 不一定会把消息 id 交回来，而撤回只认 id，所以退一步问协议端要最近几条
    消息。只认发送者是机器人自己的那几条：宁可这一张不撤回，也绝不能把用户刚发的消息删掉。

    给了 ``fingerprint``（本地封面文件的 md5）时还要再对一遍图片内容：机器人自己发的东西
    不止封面（视频、合并转发、群文件、日报图…），只按发送者取「最后一条自己的消息」会把
    它们当成封面撤掉——这正是「封面没撤回、别的消息却消失了」的成因。没给指纹就不猜：
    认不准是哪一张时返回空，让调用方跳过这次撤回。
    """
    if not fingerprint:
        return ""
    try:
        login = await asyncio.wait_for(
            call_action("get_login_info"), timeout=_RECALL_TIMEOUT
        )
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] 定时撤回：取不到机器人账号，跳过: {exc}")
        return ""
    self_id = _as_message_id(_recall_payload(login).get("user_id"))
    if not self_id:
        return ""

    if group_id.isdigit():
        action, target = "get_group_msg_history", {"group_id": int(group_id)}
    elif user_id.isdigit():
        action, target = "get_friend_msg_history", {"user_id": int(user_id)}
    else:
        return ""

    try:
        resp = await asyncio.wait_for(
            call_action(action, count=_RECALL_HISTORY_COUNT, **target),
            timeout=_RECALL_TIMEOUT,
        )
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] 定时撤回：协议端不支持 {action}，跳过: {exc}")
        return ""

    messages = _recall_payload(resp).get("messages")
    if not isinstance(messages, list):
        return ""
    for item in reversed(messages):
        if not isinstance(item, dict):
            continue
        sender = item.get("sender")
        sender_id = (
            _as_message_id(sender.get("user_id")) if isinstance(sender, dict) else ""
        )
        if not sender_id:
            # 有的协议端不带 sender，只把发送者放在消息顶层的 user_id
            sender_id = _as_message_id(item.get("user_id"))
        if not sender_id or sender_id != self_id:
            continue
        # 必须图片内容对得上：对不上说明这条自己的消息是视频/合并转发之类，不是那张封面
        if not _message_matches_image(item, fingerprint):
            continue
        return _as_message_id(item.get("message_id"))
    return ""


class AutoRecall:
    """定时撤回自己发出的消息：一条消息一个定时任务，插件重载时统一取消。"""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    def schedule(
        self, call_action: Callable[..., Awaitable[Any]], message_id: str, delay: int
    ) -> bool:
        """在 ``delay`` 秒后撤回这条消息；没 id 或没时长时返回 False。"""
        target = _as_message_id(message_id)
        if delay <= 0 or not target:
            return False
        self.spawn(self._recall_later(call_action, target, int(delay)))
        return True

    def spawn(self, coro: Awaitable[None]) -> None:
        """把一个「到点撤回」的协程挂进来；插件重载时随其余任务一起取消。"""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _recall_later(
        self,
        call_action: Callable[..., Awaitable[Any]],
        message_id: str,
        delay: int,
    ) -> None:
        try:
            await asyncio.sleep(delay)
            await asyncio.wait_for(
                call_action("delete_msg", message_id=int(message_id)),
                timeout=_RECALL_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 撤回失败（超时、已被手动删掉、权限不足）只值一条告警：图早就发出去了
            logger.warning(f"[{PLUGIN_NAME}] 定时撤回失败（消息 {message_id}）: {exc}")

    async def close(self) -> None:
        """插件重载/卸载：取消所有还没到点的定时器（连接已随重载失效）。"""
        if not self._tasks:
            return
        pending = list(self._tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        logger.info(f"[{PLUGIN_NAME}] 已取消 {len(pending)} 个未到点的封面撤回任务")


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESC, PLUGIN_VERSION, PLUGIN_REPO)
class ComicParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.settings = PluginSettings.from_config(self.config)
        self.data_dir = self._resolve_data_dir()
        self.save_root = self._resolve_save_dir()
        self.temp_root = self._resolve_temp_dir()
        self.guard = AccessGuard(self.settings)
        # 累计数落盘（重载不丢），本次运行的增量在内存里另算
        self.stats = DownloadStats(self.data_dir / STATS_FILENAME)
        self.group_files = GroupFileUploader()
        # 定时撤回：发出去的封面到点自己删（见 _recall_cover_later）
        self.auto_recall = AutoRecall()
        self._recall_skip_logged = False
        self.channels = build_channels(self.settings)
        self._commands = command_map(self.channels)
        # 作品黑名单要按渠道认 ID 与链接，所以排在渠道之后建
        self.id_blacklist = IdBlacklist.from_settings(self.settings, self.channels)
        self.search_service = SearchService(self.channels, self.settings)
        # AI 工具：待确认下载队列；后台任务的强引用集合，避免任务被垃圾回收
        self.pending = PendingDownloads(self.settings.llm_confirm_ttl)
        self._tool_tasks: set[asyncio.Task[None]] = set()
        # 加载期起的后台任务：补齐运行依赖、准备打码运行时（见 initialize）
        self._deps_task: asyncio.Task[None] | None = None
        self._jm_deps_task: asyncio.Task[None] | None = None
        self._model_task: asyncio.Task[None] | None = None
        self.ranking_service = RankingService(self.channels, self.settings)
        # 本会话最近一次列表是谁出的（search / ranking）：序号下载与翻页按它决定先问谁
        self._index_source: dict[str, str] = {}
        # 文本进度的上一条发出时刻：跨下载、搜索共用一道最短间隔，避免消息砸屏
        self._progress_last_sent = 0.0
        # 封面：权重默认不随插件分发，缺失时按配置自动下载（见 initialize）
        self.models_dir = Path(__file__).resolve().parent / "models"
        self.model_weights = ModelWeights(
            self.models_dir,
            preset=self.settings.nsfw_model_preset,
            auto_download=self.settings.nsfw_auto_download,
            download_url=self.settings.nsfw_model_url,
            proxy=self.settings.proxy,
        )
        self.nsfw_detector = create_detector(
            self.model_weights,
            threshold=self.settings.nsfw_threshold,
            imgsz=self.settings.nsfw_imgsz,
        )
        self.cover_service = CoverService(
            self.nsfw_detector,
            self.temp_root,
            send_caption=self.settings.cover_caption,
            censor=self.settings.cover_censor,
            censor_style=self.settings.cover_censor_style,
            censor_block=self.settings.cover_censor_block,
            censor_padding=self.settings.cover_censor_padding,
            full_censor_area=self.settings.cover_full_censor_area,
        )
        # 榜单图片版：与封面共用同一个检测器与打码参数（打码开关也是同一个）
        self.ranking_card = RankingCardRenderer(
            self.temp_root,
            self.nsfw_detector,
            columns=self.settings.ranking_image_columns,
            page_size=self.settings.ranking_image_page_size,
            show_author=self.settings.ranking_image_show_author,
            show_id=self.settings.ranking_image_show_id,
            censor=self.settings.cover_censor,
            censor_style=self.settings.cover_censor_style,
            censor_block=self.settings.cover_censor_block,
            censor_padding=self.settings.cover_censor_padding,
            full_censor_area=self.settings.cover_full_censor_area,
            cache_ttl=self.settings.ranking_cache_ttl,
        )
        # 插件视图 views/panel：拿同一套检测器与打码函数试封面打码，参数由页面自带
        self.panel = PanelService(
            self.models_dir,
            self.temp_root,
            preset=self.settings.nsfw_model_preset,
            threshold=self.settings.nsfw_threshold,
            imgsz=self.settings.nsfw_imgsz,
            style=self.settings.cover_censor_style,
            block=self.settings.cover_censor_block,
            padding=self.settings.cover_censor_padding,
            full_area=self.settings.cover_full_censor_area,
            auto_download=self.settings.nsfw_auto_download,
            download_url=self.settings.nsfw_model_url,
            proxy=self.settings.proxy,
            plugin_info={
                "name": PLUGIN_NAME,
                "display_name": PLUGIN_DISPLAY_NAME,
                "version": PLUGIN_VERSION,
                "data_dir": str(self.data_dir),
                "models_dir": str(self.models_dir),
            },
            channels_provider=lambda: self.channels,
            tasks_provider=self._panel_tasks,
            health_provider=lambda: check_health(self.settings, self.channels).snapshot(),
            stats_provider=lambda: self.stats.snapshot().snapshot(),
            stats_reset=self.stats.reset,
            config_provider=lambda: self.config,
            config_writer=self._panel_save_config,
            schema_path=Path(__file__).resolve().parent / "_conf_schema.json",
        )
        self._register_panel_apis()
        self._semaphore = asyncio.Semaphore(self.settings.max_concurrent_tasks)
        # 体积抽样单独一条通道：它不属于下载队列，也不该跟下载抢并发。
        # 全局只允许一轮抽样在跑——同一时刻几个人连着发「简介」时，排队量体积
        # 总比几轮同时打图床（还各自带着下载）更容易招来风控
        self._sample_lock = asyncio.Lock()
        # 正在跑的任务：排队提示与「前面下到哪」都读它
        self._running: dict[int, _RunningTask] = {}
        self._task_seq = 0
        # 每个会话记一串最近的下载请求（队尾是刚下的那本），供 `/comic retry` 原样重放：
        # 不加参数重放队尾，加 `全部` 按记录顺序把中断过的每本都接着下。
        # 落盘：重载会重建实例，只放内存的话重载中断后 `/comic retry` 就查不到记录了
        self._last_request: dict[str, list[_LastRequest]] = self._load_last_requests()
        # 测速排名是上个配置周期的结论：配置改过（域名清单、代理、阈值）就该重新测
        DOMAIN_RACE_CACHE.clear()
        self._clean_temp_on_start()

        logger.info(
            f"[{PLUGIN_NAME}] 已加载渠道: {', '.join(self.channels) or '无'}；"
            f"保存目录: {self.save_root}"
        )

    async def initialize(self) -> None:
        """插件激活时核对运行依赖，并准备打码运行时（依赖 + 权重）。

        都放后台任务里：几十 MB 的安装与下载不该拖住插件加载，也不该挡住其它命令。
        打码默认关闭，只有「发封面」与「给封面打码」都开着才需要准备。
        """
        await self._sync_llm_tools()
        # 依赖先按「磁盘上到底有没有」查一遍：AstrBot 自己的补装只在插件导入抛
        # ModuleNotFoundError 时才触发，而 import 过的包会留在 sys.modules 里，
        # 文件删了也不影响导入——那条路径在这台机器上永远走不到（见 core/deps_guard.py）
        try:
            missing = self._missing_runtime_dependencies()
        except Exception as exc:
            missing = []
            logger.warning(f"[{PLUGIN_NAME}] ⚠️ 运行依赖自检失败，跳过自动补装: {exc}")
        if missing:
            self._deps_task = asyncio.create_task(self._install_runtime_dependencies(missing))
        # 启用了禁漫天堂却缺 jmcomic：后台补装（渠道关掉就不管，别打扰人）
        jm_channel = self.channels.get("jmcomic")
        if jm_channel is not None and jm_channel.enabled and not jmcomic_installed():
            self._jm_deps_task = asyncio.create_task(self._prepare_jm_dependency())
        if not self._needs_censor_runtime():
            return
        logger.info(f"[{PLUGIN_NAME}] 封面打码已开启，检查运行时依赖与权重")
        self._model_task = asyncio.create_task(self._prepare_censor_runtime())

    def _missing_runtime_dependencies(self) -> list[MissingDependency]:
        """当前配置需要、但磁盘上确实找不到的依赖。"""
        return missing_dependencies(
            pack_format=self.settings.pack_format,
            channel_names=tuple(self.settings.enabled_channel_names),
            image_search=self.settings.image_search_enabled,
        )

    async def _install_runtime_dependencies(self, missing: list[MissingDependency]) -> None:
        """按依赖清单把缺的补装到磁盘；失败只记日志，不影响下载与打包。"""
        try:
            if await ensure_dependencies(missing):
                logger.info(f"[{PLUGIN_NAME}] 运行依赖已就位，重载插件即可让它们生效")
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] ⚠️ 自动补装依赖出错: {exc}")

    async def _prepare_jm_dependency(self) -> None:
        """按需装 jmcomic；失败只记日志，渠道自己会照常报「缺少运行依赖」。"""
        try:
            if await ensure_jmcomic():
                logger.info(f"[{PLUGIN_NAME}] 禁漫天堂的依赖已就位")
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] ⚠️ 自动安装 jmcomic 出错: {exc}")

    def _needs_censor_runtime(self) -> bool:
        """打码运行时是否用得上：开了打码，并且确实有要打码的图。

        出图的有两条路——下载完成后发的那张封面、榜单图片版；任一在用就得备好检测器。
        权重是否自动下载由「缺失时自动下载权重」单独决定，但依赖（onnxruntime）只要
        打算打码就得有，否则图对不上检测，只能整张糊或者干脆不发。
        """
        if not self.settings.cover_censor:
            return False
        if self.settings.cover_send:
            return True
        return self._ranking_image_enabled()

    def _ranking_image_enabled(self) -> bool:
        """榜单会不会出图：总开关打开且输出形态里包含图片。"""
        return bool(
            self.settings.ranking_enabled
            and self.settings.ranking_output in ("image", "both")
        )

    async def _prepare_censor_runtime(self) -> None:
        """按需补齐打码运行时：先确保 onnxruntime，再按配置取权重。

        每次插件加载（含重载）都会走一遍，依赖已在位时只是两次 find_spec，开销可忽略。
        任何一步失败都只记日志，不影响下载与打包。
        """
        if not await ensure_onnxruntime():
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 没有可用的 onnxruntime，本次加载不做封面打码；"
                "装好后重载插件即可"
            )
            return
        # 依赖到位后会话才建得起来，清掉旧状态让它重新加载
        self.nsfw_detector.reset()

        if not self.settings.nsfw_auto_download:
            return
        try:
            path, downloaded = await self.model_weights.ensure()
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 预取 NSFW 权重失败: {exc}")
            return

        if downloaded and path is not None:
            self.nsfw_detector.reset()
            logger.info(f"[{PLUGIN_NAME}] NSFW 权重已就绪：{path.name}")

    def _clean_temp_on_start(self) -> None:
        """按配置在加载时清空临时目录。

        下载线程不随插件卸载停下，异常退出（崩溃、强杀）时 terminate 也不会跑，半成品
        会一直占着磁盘；加载这一刻不可能有下载在跑，因此是安全的清理时机。
        """
        if not self.settings.clean_temp_on_start or not self.temp_root.exists():
            return
        removed = 0
        for entry in self.temp_root.iterdir():
            Packer.cleanup(entry)
            removed += 1
        if removed:
            logger.info(f"[{PLUGIN_NAME}] 启动清理：已删除 {removed} 个临时目录")

    async def terminate(self) -> None:
        """重载/卸载时结束进行中的下载：先标好中断原因与进度，再按配置清理临时目录。

        下载跑在线程池里，插件卸载并不会让它停，结果也无处投递——留着只会继续占带宽与
        磁盘，所以这里取消。取消前要先把「为什么停、停在哪」写进令牌：目录随即会被清掉，
        任务层再去数只能数出 0，那样给用户的报告就是假的。
        """
        for running in self._running.values():
            running.cancel.cancel(INTERRUPT_RELOAD, running.state)

        for channel in self.channels.values():
            for summary in channel.cancel_downloads():
                logger.info(f"[{PLUGIN_NAME}] 重载中断下载：{summary}")

        self._running.clear()
        self.panel.close()
        # 到点才撤的定时器不能跟着旧实例留着：协议端连接已随重载失效
        await self.auto_recall.close()

        if not self.temp_root.exists():
            return
        # 「启动时清理临时目录」开着说明下次加载会把断点一起删掉，留着也没用；关着才留
        keep_breakpoints = (
            self.settings.resume_ttl > 0 and not self.settings.clean_temp_on_start
        )
        removed = 0
        for entry in self.temp_root.iterdir():
            if keep_breakpoints and entry.name == RESUME_DIRNAME:
                continue
            Packer.cleanup(entry)
            removed += 1
        if removed:
            logger.info(f"[{PLUGIN_NAME}] 已清理 {removed} 个临时目录")
        if keep_breakpoints:
            logger.info(f"[{PLUGIN_NAME}] 断点已保留，重载后可接着下")

    # ==================== 插件视图：漫画下载器面板 ====================

    def _register_panel_apis(self) -> None:
        """注册 views/panel（漫画下载器面板）需要的接口。

        老版本 AstrBot 没有 register_web_api：这里只跳过这一个视图，插件其余功能照旧。
        """
        register_api = getattr(self.context, "register_web_api", None)
        if plugin_web is None or not callable(register_api):
            logger.info(
                f"[{PLUGIN_NAME}] 当前 AstrBot 不支持插件视图 Web API，插件面板不可用"
            )
            return

        for route, handler, methods, desc in (
            (
                f"/{PLUGIN_NAME}/panel/describe",
                self.api_panel_describe,
                ["GET"],
                "插件面板：首屏元信息（运行时、档位、渠道、默认参数）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/upload",
                self.api_panel_upload,
                ["POST"],
                "插件面板：上传待测图片",
            ),
            (
                f"/{PLUGIN_NAME}/panel/score",
                self.api_panel_score,
                ["POST"],
                "插件面板：露骨度评分",
            ),
            (
                f"/{PLUGIN_NAME}/panel/censor",
                self.api_panel_censor,
                ["POST"],
                "插件面板：按框打码并返回预览",
            ),
            (
                f"/{PLUGIN_NAME}/panel/download",
                self.api_panel_download,
                ["GET"],
                "插件面板：下载最近一次打码结果",
            ),
            (
                f"/{PLUGIN_NAME}/panel/settings",
                self.api_panel_settings,
                ["GET", "POST"],
                "插件面板：读取 / 保存插件配置",
            ),
            (
                f"/{PLUGIN_NAME}/panel/status",
                self.api_panel_status,
                ["GET"],
                "插件面板：运行时、权重、渠道、任务与磁盘状态",
            ),
            (
                f"/{PLUGIN_NAME}/panel/images/delete",
                self.api_panel_image_delete,
                ["POST"],
                "插件面板：释放一张暂存图片",
            ),
            (
                f"/{PLUGIN_NAME}/panel/stats/reset",
                self.api_panel_stats_reset,
                ["POST"],
                "插件面板：把累计下载计数清零",
            ),
            (
                f"/{PLUGIN_NAME}/panel/channels",
                self.api_panel_channels,
                ["GET"],
                "插件面板：可用渠道清单（是否启用、能否取封面）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/channels/fetch",
                self.api_panel_channels_fetch,
                ["POST"],
                "插件面板：按渠道 + 作品 ID/链接取元信息与封面",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models",
                self.api_panel_models,
                ["GET"],
                "插件面板：模型清单（类别、大小、来源、许可、是否已装）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/download",
                self.api_panel_model_download,
                ["POST"],
                "插件面板：下载指定档位的权重",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/status",
                self.api_panel_model_status,
                ["GET"],
                "插件面板：权重下载进度与各档位状态",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/upload",
                self.api_panel_model_upload,
                ["POST"],
                "插件面板：手动上传权重文件（先暂存）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/install",
                self.api_panel_model_install,
                ["POST"],
                "插件面板：把上传的权重装成指定档位",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/delete",
                self.api_panel_model_delete,
                ["POST"],
                "插件面板：删除指定档位已下载的权重",
            ),
        ):
            register_api(route, handler, methods, desc)

    async def api_panel_describe(self) -> Any:
        """页面首屏：能选哪些档位、各项默认值是多少。"""
        return plugin_web.json_response({"status": "ok", "data": self.panel.describe()})

    async def api_panel_upload(self) -> Any:
        """收一张图进暂存表，返回 id 与原始尺寸。

        体积自己卡：插件扩展路由没有统一的体积上限，页面传来的东西一律不可信。
        """
        files = await plugin_web.request.files()
        upload = files.get("file")
        if upload is None:
            return plugin_web.error_response("没有收到图片（表单字段名固定为 file）", status_code=400)

        raw = await upload.read(PANEL_MAX_UPLOAD_BYTES + 1)
        if len(raw) > PANEL_MAX_UPLOAD_BYTES:
            limit_mb = PANEL_MAX_UPLOAD_BYTES // 1024 // 1024
            return plugin_web.error_response(f"图片超过 {limit_mb}MB，换张小一点的", status_code=413)

        try:
            # 落盘 + 校验尺寸都要读整张图，丢线程里，别卡住事件循环
            image = await asyncio.to_thread(
                self.panel.add_image, raw, Path(upload.filename or "").suffix.lower()
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response(
            {
                "status": "ok",
                "data": {
                    "image_id": image.id,
                    "width": image.width,
                    "height": image.height,
                    "bytes": image.size,
                },
            }
        )

    async def api_panel_score(self) -> Any:
        """按页面给的档位/阈值/输入尺寸评分。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = await self.panel.score(
                str(payload.get("image_id") or ""),
                preset=str(payload.get("preset") or ""),
                threshold=payload.get("threshold"),
                imgsz=payload.get("imgsz"),
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_censor(self) -> Any:
        """按页面给的框与样式打码，返回可预览的 data URL。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = await self.panel.censor(
                str(payload.get("image_id") or ""),
                boxes=payload.get("boxes"),
                style=payload.get("style"),
                block=payload.get("block"),
                padding=payload.get("padding"),
                full_area=payload.get("full_area"),
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    def _panel_tasks(self) -> dict[str, Any]:
        """面板「状态」页要的任务快照：真正在跑的几个、还在排队的几个。"""
        items = []
        for task in self._running.values():
            state = task.state
            items.append(
                {
                    "label": task.label,
                    "session_id": task.session_id,
                    "started": task.started,
                    "done": getattr(state, "done", 0) if state is not None else 0,
                    "total": getattr(state, "total", 0) if state is not None else 0,
                }
            )
        running = [item for item in items if item["started"]]
        return {
            "running_count": len(running),
            "queue_count": len(items) - len(running),
            "running": running[:8],
        }

    def _panel_save_config(self, values: dict[str, Any]) -> None:
        """把面板提交的 ``{"组.键": 值}`` 合并进插件配置并落盘。

        分组的键不存在时新建：老配置可能还没有这个分组，直接写会丢掉整组。
        """
        for path, value in values.items():
            parts = [part for part in str(path).split(".") if part]
            if len(parts) < 2:
                continue
            node: Any = self.config
            for part in parts[:-1]:
                child = node.get(part)
                if not isinstance(child, dict):  # 老配置可能还没有这个分组
                    child = {}
                    node[part] = child
                node = child
            node[parts[-1]] = value
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()

    async def api_panel_settings(self) -> Any:
        """面板「设置」页：schema 摊平后的表单 + 当前值。"""
        if plugin_web.request.method == "POST":
            payload = await plugin_web.request.json(default={})
            if not isinstance(payload, dict):
                return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
            try:
                data = self.panel.save_settings(payload.get("values"))
            except PanelError as exc:
                return plugin_web.error_response(str(exc), status_code=400)
            return plugin_web.json_response({"status": "ok", "data": data})
        return plugin_web.json_response({"status": "ok", "data": self.panel.settings()})

    async def api_panel_status(self) -> Any:
        """面板「状态」页的全景快照。"""
        return plugin_web.json_response({"status": "ok", "data": self.panel.status()})

    async def api_panel_stats_reset(self) -> Any:
        """把累计下载计数清零；返回新快照，页面直接重画。"""
        try:
            data = self.panel.reset_stats()
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_channels(self) -> Any:
        """渠道清单：页面据此决定「渠道测试」能不能用、支持哪些能力。"""
        return plugin_web.json_response({"status": "ok", "data": {"channels": self.panel.channels()}})

    async def api_panel_image_delete(self) -> Any:
        """页面删掉一张图时，把后端暂存的那份也释放掉（本来就不在也不算错）。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        removed = self.panel.remove_image(payload.get("image_id"))
        return plugin_web.json_response({"status": "ok", "data": {"removed": removed}})

    async def api_panel_channels_fetch(self) -> Any:
        """按渠道取一本作品的元信息与封面（封面进面板的图片暂存表）。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = await self.panel.fetch_from_channel(
                payload.get("channel"), payload.get("text")
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_models(self) -> Any:
        """「模型下载」页的清单：全部档位 + 下载进度快照。"""
        return plugin_web.json_response(
            {
                "status": "ok",
                "data": {
                    "models_dir": str(self.panel.models_dir),
                    "models": self.panel.models(),
                    "download": self.panel.model_status(),
                },
            }
        )

    async def api_panel_model_download(self) -> Any:
        """下载页面选中的权重档位；下载在后台跑，进度靠 status 接口轮询。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = await self.panel.download_model(
                payload.get("preset"),
                payload.get("mode"),
                payload.get("custom_url"),
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_model_status(self) -> Any:
        """当前下载进度 + 各档位状态。"""
        return plugin_web.json_response({"status": "ok", "data": self.panel.model_status()})

    async def api_panel_model_upload(self) -> Any:
        """收一个用户手动上传的 .onnx：先暂存，再由页面挑档位安装。

        体积自己卡（插件扩展路由没有统一上限）；只认得出来的整文件，太小的一律拒掉。
        """
        files = await plugin_web.request.files()
        upload = files.get("file")
        if upload is None:
            return plugin_web.error_response("没有收到权重文件（表单字段名固定为 file）", status_code=400)

        raw = await upload.read(PANEL_MODEL_UPLOAD_MAX_BYTES + 1)
        try:
            data = self.panel.stash_uploaded_model(raw, upload.filename or "")
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_model_install(self) -> Any:
        """把暂存的上传权重装成某个档位。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = self.panel.install_uploaded_model(
                payload.get("upload_id"), payload.get("preset")
            )
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_model_delete(self) -> Any:
        """删掉某个档位已下载的权重。"""
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            return plugin_web.error_response("请求体必须是 JSON 对象", status_code=400)
        try:
            data = self.panel.delete_model(payload.get("preset"))
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=400)
        return plugin_web.json_response({"status": "ok", "data": data})

    async def api_panel_download(self) -> Any:
        """把该图最近一次打码结果当文件发出去（视图走 bridge.download）。"""
        image_id = str(plugin_web.request.query.get("image_id") or "")
        try:
            path, filename = self.panel.download_path(image_id)
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=404)
        mime = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
        return plugin_web.file_response(path, filename=filename, content_type=mime)

    # ==================== 命令 ====================

    # 推荐入口：整条作品链接自带站点，不用记命令；各渠道命令保留给「只有 ID」的场景
    @filter.command("comic")
    async def cmd_comic(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载链接指向的整本漫画，自动识别站点；`/comic sou 关键词` 搜所有渠道。"""
        async for result in self._handle_comic(event, self._command_args(event)):
            yield result

    # 指令注册用站点全称，日常敲的缩写走别名；提示文案里展示的仍是缩写（见 cmd_help）
    @filter.command("jmcomic", alias={"jm"})
    async def cmd_jmcomic(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载禁漫天堂作品；`/jm sou 关键词` 只搜禁漫天堂。"""
        async for result in self._handle_download(
            event, "jmcomic", self._command_args(event)
        ):
            yield result

    @filter.command("nhentai", alias={"nh"})
    async def cmd_nhentai(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载 nhentai 作品；`/nh sou 关键词` 只搜 nhentai。"""
        async for result in self._handle_download(
            event, "nhentai", self._command_args(event)
        ):
            yield result

    @filter.command("picacg", alias={"pica"})
    async def cmd_picacg(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载哔咔漫画；`/pica sou 关键词` 只搜哔咔（需已填账号）。"""
        async for result in self._handle_download(
            event, "picacg", self._command_args(event)
        ):
            yield result

    @filter.command("hanime1", alias={"hm", "ha", "hanime"})
    async def cmd_hanime1(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载 Hanime1 漫画；`/hm sou 关键词` 只搜 Hanime1。"""
        async for result in self._handle_download(
            event, "hanime1", self._command_args(event)
        ):
            yield result

    @filter.command("wnacg", alias={"ssmh", "wn"})
    async def cmd_wnacg(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载紳士漫畫作品；`/ssmh sou 关键词` 只搜紳士漫畫。"""
        async for result in self._handle_download(
            event, "wnacg", self._command_args(event)
        ):
            yield result

    @filter.command("ehentai", alias={"eh"})
    async def cmd_ehentai(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """下载 E-Hentai 作品；`/eh sou 关键词` 只搜 E-Hentai。"""
        async for result in self._handle_download(
            event, "ehentai", self._command_args(event)
        ):
            yield result

    # 说明与站点速查都有两个入口：`/comic help`、`/comic site` 是标准写法，
    # 老命令名继续留着；两条统一走下面的渲染函数，文案只维护一处
    @filter.command("漫画帮助", alias={"comichelp"})
    async def cmd_help(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看可用渠道与用法（与 `/comic help` 同一份文案）。"""
        yield event.plain_result(self._render_help_text())

    def _render_help_text(self) -> str:
        """拼出说明正文：只列命令与当前设置，站点链接明细交给 `/comic site`。"""
        packs = " / ".join(PACK_FORMATS)
        progress_labels = {"emoji": "贴表情", "text": "文本进度", "none": "关闭"}
        template_labels = {
            "id_short_title": "[简写ID]标题",
            "id_short_title_pw": "[简写ID]标题 + 密码",
            "id_title": "[ID]标题",
            "id_title_pw": "[ID]标题 + 密码",
            "title_id": "标题[ID]",
            "title_id_pw": "标题[ID] + 密码",
            "id_only": "仅 ID",
            "title_only": "仅标题",
            "custom": "自定义模板",
        }
        if self.settings.upload_to_group_file:
            folder = self.settings.group_file_folder
            group_file_text = f"群文件「{folder}」" if folder else "群文件 根目录"
        else:
            group_file_text = "群文件 关闭"
        if self.settings.segment_timeout > 0:
            minutes = max(1, round(self.settings.segment_timeout / 60))
            resume_desc = f"每 {minutes} 分钟"
        else:
            resume_desc = "关闭"
        searchable = [
            channel
            for channel in self.channels.values()
            if channel.enabled and channel.supports_search
        ]
        if not self.settings.search_enabled:
            search_lines = "关键词搜索：未启用（在插件配置的「搜索」里打开）\n"
        elif searchable:
            search_lines = (
                f"/comic sou <关键词> — 一次搜 {len(searchable)} 个渠道；"
                "/<渠道命令> sou <关键词> 只搜一个\n"
                "筛选：tag: author: actor: work: parody: group: language:"
                "（前缀加 - 排除，值含空格加引号）\n"
            )
        else:
            search_lines = "当前没有支持搜索的渠道\n"
        # 搜图是独立开关：与关键词搜索分开列，用户才知道截图这条路存在
        search_lines += (
            "搜图：/comic 搜图 [严格] + 截图（也认 图搜 / img / 以图搜）\n"
            if self.settings.image_search_enabled
            else "搜图：未启用（在插件配置的「搜图」里打开）\n"
        )
        cover_desc = "关闭"
        if self.settings.cover_send:
            cover_desc = "发一张（已打码）" if self.settings.cover_censor else "发一张"
        rankable = [
            channel
            for channel in self.channels.values()
            if channel.enabled and channel.supports_ranking
        ]
        if not self.settings.ranking_enabled:
            ranking_lines = "未启用（在插件配置的「排行榜」里打开）\n"
        elif not rankable:
            ranking_lines = "当前没有支持排行榜的渠道\n"
        else:
            windows = "|".join(board_label(item) for item in RANKING_BOARDS)
            output_labels = {"text": "文字版", "image": "图片版", "both": "文字 + 图片"}
            ranking_tail = [
                f"默认{board_label(self.settings.ranking_default_board)}，缺档自动改看最近一档",
                f"输出 {output_labels.get(self.settings.ranking_output, '文字版')}",
            ]
            cap_label = self.settings.ranking_cap_label
            if cap_label:
                ranking_tail.append(f"超 {cap_label} 的不进榜")
            ranking_lines = (
                f"/comic 排行 [{windows}] — 聚合 {len(rankable)} 个渠道；"
                "/<渠道命令> 排行 只看一个\n"
                f"{' · '.join(ranking_tail)}\n"
            )
        index_minutes = max(1, SEARCH_RESULT_TTL // 60)
        lists_available = (self.settings.ranking_enabled and bool(rankable)) or (
            self.settings.search_enabled and bool(searchable)
        )
        index_lines = (
            f"回 /comic <序号> 下载（/<渠道命令> <序号> 同效）；"
            f"引用结果消息只回一个数字也认；"
            f"/comic 下一页、/comic 上一页 翻页；序号 {index_minutes} 分钟内有效\n"
            if lists_available
            else ""
        )
        # 只写「章节」时列目录，写「章节 1-20」时只下这几章；默认范围配过就一并说明，
        # 否则用户会以为「明明没写章节，怎么只下了前几章」
        chapter_default = (self.settings.chapter_default_range or "").strip()
        chapter_lines = (
            "分章节：/<渠道命令> <ID> 章节 — 列章节目录；"
            "后面再写范围（1-20 / 最新5 / 100-）只下这几章\n"
        ) + (
            f"默认只下 章节 {chapter_default}（在配置的「默认下载章节」里改）\n"
            if chapter_default
            else ""
        )
        text = (
            f"📚 {PLUGIN_DISPLAY_NAME} · 用法速查\n\n"
            f"📥 下载\n"
            f"/comic <作品链接> [格式] — 自动识别站点\n"
            f"/<渠道命令> <ID 或链接> [格式] — 只走该渠道\n"
            f"末尾加词：封面（只发封面图）、简介（只看作品信息）\n"
            f"{chapter_lines}"
            f"格式：默认 {self.settings.pack_format}，可选 {packs}，写在末尾只改这一次\n\n"
            f"🔍 搜索\n"
            f"{search_lines}\n"
            f"🏆 排行榜\n"
            f"{ranking_lines}\n"
            f"🔢 结果与任务\n"
            f"{index_lines}"
            f"/comic stop [全部] 取消 · /comic retry [全部] 接着下 · "
            f"/comic status [全部] 看排队\n\n"
            f"🩺 维护（管理员）\n"
            f"/comic 测试 [渠道 ID] 环境自检 / 试一个渠道 · /comic 统计 下载计数 · "
            f"/comic 清理 清过期临时文件\n"
            f"面板：插件详情页 →「漫画下载器面板」（打码测试 / 模型下载 / "
            f"渠道测试 / 状态 / 设置）\n\n"
            f"🌐 渠道\n"
            f"{describe_channels(self.channels)}\n\n"
            f"⚙️ 当前设置\n"
            f"密码{'已设置' if self.settings.pack_password else '未设置'} · "
            f"文件名 {template_labels.get(self.settings.filename_template, '[简写ID]标题')} · "
            f"封面 {cover_desc}\n"
            f"进度 {progress_labels.get(self.settings.progress_style, '关闭')} · "
            f"分段 {resume_desc} · {group_file_text}\n\n"
            f"站点与链接速查：/comic site　·　"
            f"渠道命令后面贴别站的作品链接也按链接走，不会下错"
        )
        return text

    @filter.command("漫画网站", alias={"comicsites", "comicsite"})
    async def cmd_sites(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """列出支持渠道的官网与作品页链接示意（与 `/comic site` 同一份文案）。"""
        yield event.plain_result(self._render_sites_text())

    def _render_sites_text(self) -> str:
        """拼出站点速查正文。"""
        enabled = sum(1 for channel in self.channels.values() if channel.enabled)
        total = len(self.channels)
        # 只说「共几个渠道」会把没启用的也算进去：用户照着列表敲命令才发现渠道没开
        return (
            f"🌐 支持的漫画网站（{enabled}/{total} 个渠道已启用）\n\n"
            f"{describe_websites(self.channels)}\n\n"
            f"到站内搜到作品后打开作品页，把 <ID> 替换成链接里的 ID，\n"
            f"再发给 /comic 就能下载；也可以直接发完整作品页链接\n"
            f"不想离开聊天：/comic sou <关键词> 一次搜所有支持搜索的渠道\n"
            f"站点域名打不开时，可在渠道配置里换成其它可用域名"
        )

    # ==================== 免命令回序号 ====================

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_index_reply(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """引用机器人刚发的列表消息、只回一个数字，直接按序号下载。

        长结果常被平台转成图片，正文里的「/comic 1」复制不出来，回一个数字更顺手；
        但只有「引用的是机器人自己的消息 + 本会话列表还没过期 + 数字落在本次条数内」
        同时成立才认：群里别人随手打的数字、引用别人的消息都不算。

        不能拿 `event.is_at_or_wake_command` 当「这是命令」的判据：AstrBot 把「引用了
        机器人的消息」也算成唤醒，而这里要接的恰好就是这种消息。带命令前缀的那条被
        唤醒检查剥掉前缀后剩「comic 1」，本来就不是纯数字，走不到下面。
        """
        if not self.settings.search_reply_index:
            return
        text = (event.get_message_str() or "").strip()
        # 作品 ID 动辄五六位，这里只接「序号」这一个量级，免得把 ID 截胡
        if not text.isdigit() or len(text) > 3:
            return
        if not _quoted_bot_message(event, max_age=float(SEARCH_RESULT_TTL)):
            return
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        indexed = self._resolve_index(session_id, text)
        if indexed is None:
            return
        # 认下这条数字就先掐断事件：陪伴类插件不该再把「1」当成闲聊接一句
        event.stop_event()
        channel, comic_id = indexed
        async for result in self._handle_download(
            event, channel.command, comic_id, allow_index=False
        ):
            yield result

    # ==================== 下载流程 ====================

    async def _handle_comic(
        self, event: AstrMessageEvent, args: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic <链接>` 下载，`/comic sou <关键词>` 搜索所有渠道。

        链接下载只认完整链接：裸 ID 无法判断站点，分享文本里的站点名也不可靠，那些走各渠道命令。
        裸数字先按「上一次搜索结果的序号」解释，免得全渠道搜索后还得先记住 ID。
        """
        # 全角空格/多空格先压成单个半角空格，`/comic　sou　名字` 也能识别
        text = " ".join((args or "").split())
        # 搜图与关键词搜索是两条链路：搜图吃图片、吐作品 ID，命中后再交给渠道去下载
        image_head, _, image_rest = text.partition(" ")
        if image_head.lower() in IMAGE_SEARCH_WORDS or (
            not text and has_image_ref(event)
        ):
            async for result in self._handle_image_search(event, image_rest.strip()):
                yield result
            return
        if not text:
            # 空参只给最短的起步路径：完整命令表在 /comic help，站点链接在 /comic site，
            # 把它们都塞进这条消息只会让「我该发什么」淹没在九行说明里
            yield event.plain_result(
                "用法：/comic <作品链接> [格式]，或回列表里的序号\n"
                "搜索 /comic sou <关键词> · 排行 /comic 排行 · 搜图 /comic 搜图 + 截图\n"
                "完整说明：/comic help　站点与链接：/comic site　"
                "出问题先 /comic 测试"
            )
            return

        head, _, rest = text.partition(" ")
        head_lower = head.lower()
        if head_lower in SEARCH_WORDS:
            async for result in self._handle_search(event, None, rest.strip()):
                yield result
            return
        if head_lower in RANKING_WORDS:
            async for result in self._handle_ranking(event, None, rest.strip()):
                yield result
            return
        if head_lower in STOP_ALL_WORDS and rest.strip().lower() in STATUS_WORDS:
            # `全部` 既能配 stop 也能配 status：先把 `/comic 全部 status` 认成查看，
            # 否则它会掉进 stop 分支，看一眼排队就把所有会话的下载全取消了
            async for result in self._handle_status(event, include_all=True):
                yield result
            return
        # 维护类命令放在下载解析之前：它们的词是固定命令词，
        # 掉进下面就会被当成作品 ID 或链接去解析
        if head_lower in HEALTH_WORDS:
            async for result in self._handle_health(event, rest.strip()):
                yield result
            return
        if head_lower in STATS_WORDS:
            async for result in self._handle_stats(event):
                yield result
            return
        if head_lower in CLEAN_WORDS:
            async for result in self._handle_clean(event):
                yield result
            return
        if head_lower in STOP_WORDS or head_lower in STOP_ALL_WORDS:
            include_all = (
                head_lower in STOP_ALL_WORDS
                or rest.strip().lower() in STOP_ALL_WORDS
            )
            async for result in self._handle_stop(event, include_all=include_all):
                yield result
            return
        if head_lower in STATUS_WORDS:
            include_all = (
                head_lower in STOP_ALL_WORDS
                or rest.strip().lower() in STOP_ALL_WORDS
            )
            async for result in self._handle_status(event, include_all=include_all):
                yield result
            return
        if head_lower in RETRY_WORDS:
            include_all = False
            override: str | None = None
            unknown: list[str] = []
            # `全部` 用来把本会话记录过的每本都接着下；剩下的词按格式认（`/comic retry 全部 zip`）。
            # 单发一个格式词时 split_pack_format 不认（它只切「有前文 + 末尾」），所以这里逐词查表
            for token in rest.split():
                token_lower = token.lower()
                if token_lower in STOP_ALL_WORDS:
                    include_all = True
                elif (fmt := PACK_FORMAT_ALIASES.get(token_lower)) is not None:
                    override = fmt
                else:
                    unknown.append(token)
            if unknown:
                yield event.plain_result(
                    f"❌ 不认识 {' '.join(unknown)}；用法：/comic retry [全部] [格式]，"
                    f"格式可选 {' / '.join(PACK_FORMATS)}，不写就接着下最近一本"
                )
                return
            async for result in self._handle_retry(
                event, override, include_all=include_all
            ):
                yield result
            return
        if not rest.strip() and (
            head_lower in SEARCH_NEXT_WORDS or head_lower in SEARCH_PREV_WORDS
        ):
            step = 1 if head_lower in SEARCH_NEXT_WORDS else -1
            async for result in self._handle_turn_page(event, step):
                yield result
            return

        # 说明与站点速查放在下载解析之前：它们的词是固定命令词，不能被当成作品 ID 或链接
        if head_lower in HELP_WORDS:
            yield event.plain_result(self._render_help_text())
            return
        if head_lower in SITE_WORDS:
            yield event.plain_result(self._render_sites_text())
            return

        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        # 末尾的格式/封面/简介/章节词只改这一次的行为（`/comic <链接> pdf`、`/pica <ID> 章节 1-20`）；
        # 搜索与翻页已在上面分流，因此关键词里的这些词不会被当成末尾选项
        try:
            directives = _parse_tail_directives(text)
        except ChapterError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        text = directives.text
        indexed = self._resolve_index(session_id, text)
        if indexed is not None:
            channel, comic_id = indexed
            # 序号已经解析成渠道 + 规范 ID，不能再让下载入口把它当成新序号
            async for result in self._handle_download(
                event,
                channel.command,
                comic_id,
                allow_index=False,
                pack_format=directives.pack_format,
                cover_only=directives.cover_only,
                info_only=directives.info_only,
                chapters=directives.chapters,
                chapter_list_only=directives.want_chapters,
            ):
                yield result
            return

        resolved = resolve_link(self.channels, text)
        if resolved is None:
            if text.isdigit():
                # 越界/过期先说清是哪一种，别让用户拿着一个序号去猜为什么不动
                hint = self._index_hint(session_id, text)
                yield event.plain_result(
                    hint
                    or (
                        "❌ 没有找到这个序号对应的结果（可能已过期）："
                        "先 /comic sou <关键词> 或 /comic 排行 看一次；"
                        "按 ID 下载请用对应渠道命令，或直接贴作品链接"
                    )
                )
            else:
                sites = "、".join(
                    channel.display_name
                    for channel in self.channels.values()
                    if channel.enabled and channel.link_template
                )
                yield event.plain_result(
                    "❌ 认不出这条链接属于哪个站点：请贴作品页的完整链接，"
                    "或用对应渠道命令按 ID 下载\n"
                    f"支持链接直下的站点：{sites or '（暂无）'}；链接格式见 /comic site"
                )
            return

        channel, _ = resolved
        async for result in self._handle_download(
            event,
            channel.command,
            text,
            pack_format=directives.pack_format,
            cover_only=directives.cover_only,
            info_only=directives.info_only,
            chapters=directives.chapters,
            chapter_list_only=directives.want_chapters,
        ):
            yield result

    def _blacklist_notice(
        self, channel: BaseChannel, comic_id: str, action: str
    ) -> str | None:
        """这次请求被作品黑名单拦下时返回提示语，放行时返回 None。

        整句可由「黑名单拦截提示」替换，可用占位符 `{channel}` / `{id}` / `{action}`。
        文案里写了不认识的占位符或花括号没配对时原样发出——一句提示的格式问题
        不该把一次拦截变成异常。
        """
        if not self.id_blacklist.blocked(channel, comic_id, action):
            return None
        template = self.settings.id_blacklist_message or DEFAULT_ID_BLACKLIST_MESSAGE
        try:
            return template.format(
                channel=channel.display_name,
                id=comic_id,
                action=ID_BLACKLIST_MESSAGE_LABELS.get(action, action),
            )
        except (KeyError, IndexError, ValueError):
            return template

    async def _handle_download(
        self,
        event: AstrMessageEvent,
        command: str,
        raw_id: str,
        allow_index: bool = True,
        pack_format: str | None = None,
        cover_only: bool = False,
        info_only: bool = False,
        chapters: ChapterSpec | None = None,
        chapter_list_only: bool = False,
    ) -> AsyncGenerator[MessageEventResult, None]:
        text = " ".join((raw_id or "").split())
        head, _, rest = text.partition(" ")
        head_lower = head.lower()
        # 翻页看的是本会话上一次搜索，与敲的是哪个渠道命令无关，先于渠道查找处理
        if not rest.strip() and (
            head_lower in SEARCH_NEXT_WORDS or head_lower in SEARCH_PREV_WORDS
        ):
            step = 1 if head_lower in SEARCH_NEXT_WORDS else -1
            async for result in self._handle_turn_page(event, step):
                yield result
            return

        if head_lower in RETRY_WORDS:
            # 重试只认 `/comic retry`：它要知道「上一条」是哪个渠道的，渠道命令无从判断
            yield event.plain_result(
                "ℹ️ 重试用 /comic retry（默认最近一本，加 全部 重放本会话每一本）"
            )
            return
        if head_lower in STATUS_WORDS:
            yield event.plain_result("ℹ️ 查看在跑与排队的下载请用 /comic status")
            return
        if head_lower in HEALTH_WORDS or head_lower in STATS_WORDS or head_lower in CLEAN_WORDS:
            yield event.plain_result(
                "ℹ️ 自检 / 统计 / 清理是全局的：请用 /comic 测试、/comic 统计、/comic 清理"
            )
            return
        # 说明与站点速查是全局的（与渠道无关），渠道命令下指回 `/comic`
        if head_lower in HELP_WORDS:
            yield event.plain_result("ℹ️ 完整说明请用 /comic help")
            return
        if head_lower in SITE_WORDS:
            yield event.plain_result("ℹ️ 站点与作品页链接速查请用 /comic site")
            return

        channel = self._commands.get(command)
        if channel is None:
            yield event.plain_result("❌ 这个下载渠道没启用：让管理员在插件配置里打开它")
            return

        if head_lower in SEARCH_WORDS:
            async for result in self._handle_search(
                event, channel, rest.strip()
            ):
                yield result
            return
        if head_lower in RANKING_WORDS:
            async for result in self._handle_ranking(
                event, channel, rest.strip()
            ):
                yield result
            return
        if head_lower in STOP_WORDS or head_lower in STOP_ALL_WORDS:
            include_all = (
                head_lower in STOP_ALL_WORDS
                or rest.strip().lower() in STOP_ALL_WORDS
            )
            async for result in self._handle_stop(event, include_all=include_all):
                yield result
            return
        if not text:
            # 示例用缩写命令：用户日常敲的就是这个，全称只是注册名
            hint = channel.display_command
            yield event.plain_result(
                f"用法：/{hint} <ID 或链接> [格式]，/{hint} sou <关键词>，/{hint} 排行\n"
                f"示例：/{hint} 123456、/{hint} 123456 pdf（这一次只用 PDF 打包）"
            )
            return

        # 末尾的格式/封面/简介/章节词只改这一次的行为（`/jm 123456 pdf`、`/jm 123456 章节 1-20`）：
        # 搜索与停止已在上面分流，所以 `/jm sou 长图` 里的「长图」仍是关键词
        try:
            directives = _parse_tail_directives(
                text,
                pack_format=pack_format,
                cover_only=cover_only,
                info_only=info_only,
                chapters=chapters,
            )
        except ChapterError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        text = directives.text
        pack_format = directives.pack_format
        cover_only = directives.cover_only
        info_only = directives.info_only
        chapters = directives.chapters

        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        denied = self.guard.check_session(session_id)
        if denied:
            yield event.plain_result(denied)
            return

        if allow_index:
            indexed = self._resolve_index(session_id, text)
            if indexed is not None:
                # 序号指向哪本就走哪个渠道：聚合搜索的结果跨渠道，命令只是入口
                channel, text = indexed
            else:
                # 序号越界/过期时说清原因，别掉进渠道的「无法识别 ID」里让人以为是 ID 写错了
                hint = self._index_hint(
                    session_id, text, channel.display_command
                )
                if hint:
                    yield event.plain_result(hint)
                    return

        # 链接自带站点，命令只是入口别名：命令与链接指向的渠道不一致时，以链接为准。
        # 否则 `/jm <nhentai 链接>` 会从链接里抠出一串数字当成 JM 的本子 ID，下到另一本
        resolved = resolve_link(self.channels, text)
        if resolved is not None:
            channel = resolved[0]

        try:
            channel.ensure_available()
            comic_id = channel.normalize_id(text)
        except PluginError as exc:
            yield event.plain_result(f"❌ {exc}")
            return

        # 作品黑名单：按「哪一本」拦，下载 / 简介 / 封面三件事各自可在配置里开关。
        # 放在取章节、看封面、看简介之前——章节目录也算「简介」那一类，
        # 免得拦了下载却还漏出一份目录
        if cover_only:
            action = ID_BLACKLIST_ACTION_COVER
        elif info_only or directives.want_chapters or chapter_list_only:
            action = ID_BLACKLIST_ACTION_INFO
        else:
            action = ID_BLACKLIST_ACTION_DOWNLOAD
        denied = self._blacklist_notice(channel, comic_id, action)
        if denied:
            yield event.plain_result(denied)
            return

        # 章节：不写范围就用配置里的默认范围；不分章节的渠道只忽略「默认范围」，
        # 但用户在命令里明确写了「章节」时必须说清为什么用不了，别静默按整本下
        chapter_spec = chapters or self._default_chapter_spec()
        if chapter_spec is not None and not channel.supports_chapters:
            if chapters is not None:
                yield event.plain_result(
                    f"❌ {channel.display_name} 不分章节：去掉「章节」再发一次就能下整本"
                )
                return
            chapter_spec = None

        # 只写「章节」不写范围 = 先看一眼章节目录，再决定下哪几章
        if directives.want_chapters or chapter_list_only:
            async for result in self._handle_chapter_list(event, channel, comic_id):
                yield result
            return

        # 「只取封面」不进任务链路：不占并发、不打包，也就不该被 retry 重放
        if cover_only:
            async for result in self._handle_cover_only(event, channel, comic_id):
                yield result
            return

        # 同理：只看信息也不进任务链路
        if info_only:
            async for result in self._handle_info_only(event, channel, comic_id):
                yield result
            return

        async for result in self._run_download(
            event, channel, comic_id, pack_format, chapter_spec
        ):
            yield result

    async def _run_download(
        self,
        event: AstrMessageEvent,
        channel: BaseChannel,
        comic_id: str,
        pack_format: str | None,
        chapter_spec: ChapterSpec | None,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """单本下载的执行段：命令与 AI 工具共用同一套调度、进度与交付。

        单独抽出来是为了让 LLM 工具能在后台复用整条链路：工具只发起，真正下载、
        发文件、记统计都在这里完成，不各写一份。
        """
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        # 记下这次要下的东西：之后不管是暂停、重载还是失败，`/comic retry` 都能原样重放
        self._remember_request(
            session_id,
            _LastRequest(
                channel.command,
                comic_id,
                pack_format,
                chapter_spec.text if chapter_spec is not None else None,
            ),
        )

        debounce_key = f"{channel.name}:{comic_id}"
        if self.guard.is_duplicate(session_id, debounce_key):
            yield event.plain_result("⏳ 这个本子刚刚请求过，请稍后再试")
            return

        chapter_note = (
            f"（章节 {chapter_spec.text}）" if chapter_spec is not None else ""
        )
        # 先登记再抢锁：排队期间也要能被 /comic stop 取消
        slot, cancel_token = self._begin_running(
            session_id, f"{channel.display_name} {comic_id}{chapter_note}"
        )
        # ok / fail / paused：暂停与取消都不是失败，表情就停在「下载中」，别贴个锤子吓人
        result_state = "fail"
        # 只有成功那次才有 outcome；统计在 finally 里按 result_state 记，失败/暂停也能计数
        outcome: DownloadOutcome | None = None
        try:
            if self._semaphore.locked():
                yield event.plain_result(self._queue_notice(session_id, slot))

            async with self._semaphore:
                running = self._running.get(slot)
                if running is not None and running.cancelled:
                    yield event.plain_result(
                        f"⏹ 已取消排队的请求：{channel.display_name} {comic_id}"
                    )
                    return
                if running is not None:
                    running.started = True
                # 贴表情先贴「开始」；贴不上就安静收场，只有选了「文本进度」才发文本
                use_reaction, use_text_progress = await self._begin_progress(event)
                if use_text_progress:
                    # 只有「文本进度」才补开始消息：贴上了表情等于「已开始」，
                    # 贴表情与「关闭」都不该再多一条用户没要的提示
                    fmt_note = (
                        f"（{describe_pack_format(pack_format)}）"
                        if pack_format
                        else ""
                    )
                    yield event.plain_result(
                        f"⏳ 开始下载 {channel.display_name} {comic_id}{fmt_note}"
                        f"{chapter_note}…"
                    )
                task = DownloadTask(
                    channel,
                    self.settings,
                    self.temp_root,
                    self.save_root,
                    pack_format=pack_format,
                )
                try:
                    # 传规范化后的 ID 而不是用户原话：搜索序号（`/pica 1`）与作品链接
                    # 都已在上面解析成 comic_id，再交给任务重新 normalize 会把序号当 ID
                    outcome = await task.run(
                        comic_id,
                        self._progress_callback(event, use_text_progress, slot),
                        cancel_token,
                        chapters=chapter_spec,
                    )
                except (DownloadPaused, DownloadCancelled) as exc:
                    # 到点暂停 / 手动取消：断点留着，允许马上再发一次接着下
                    result_state = "paused"
                    self.guard.forget(session_id, debounce_key)
                    yield event.plain_result(str(exc))
                    return
                except PluginError as exc:
                    self.guard.forget(session_id, debounce_key)
                    yield event.plain_result(f"❌ {exc}")
                    return
                except Exception as exc:  # 兜底：任何未预期异常都不该让插件静默失联
                    self.guard.forget(session_id, debounce_key)
                    logger.error(f"[{PLUGIN_NAME}] 下载失败: {exc}")
                    yield event.plain_result(
                        "❌ 下载出错了：这次没能完成，重发一次命令再试"
                    )
                    return

                try:
                    # 黑名单勾了「封面」时整本照下、但不补发封面：
                    # 「只想拦封面」的配置下下载本身是放行的，封面要单独判一次
                    cover_blocked = self.id_blacklist.blocked(
                        channel, comic_id, ID_BLACKLIST_ACTION_COVER
                    )
                    if self.settings.cover_send and not cover_blocked:
                        async for item in self._deliver_cover(event, outcome):
                            yield item
                    async for result in self._deliver(event, outcome):
                        yield result
                finally:
                    if self.settings.auto_delete_after_send:
                        # 删的是整本目录（几百张图）+ 打包产物：机械盘/网络盘上可能上百毫秒
                        await asyncio.to_thread(task.cleanup, outcome)
                result_state = "ok"
        finally:
            self._end_running(slot)
            self._record_download_stat(channel, result_state, outcome)
            # 暂停/取消时表情停在「下载中」，别贴个锤子吓人
            if result_state != "paused":
                await self._react(event, "done" if result_state == "ok" else "fail")

    # ==================== AI 工具（LLM function-calling）====================

    async def _sync_llm_tools(self) -> None:
        """按配置启用/停用 comic_* 工具；旧版 AstrBot 没有这对方法时静默跳过。"""
        activate = getattr(self.context, "activate_llm_tool_async", None)
        deactivate = getattr(self.context, "deactivate_llm_tool_async", None)
        wanted = {
            "comic_search": self.settings.llm_enabled and self.settings.llm_search,
            "comic_download": self.settings.llm_enabled and self.settings.llm_download,
            "comic_download_index": (
                self.settings.llm_enabled and self.settings.llm_download
            ),
            "comic_confirm": self.settings.llm_enabled and self.settings.llm_download,
        }
        for name in LLM_TOOL_NAMES:
            try:
                if wanted.get(name):
                    if callable(activate):
                        await activate(name)
                elif callable(deactivate):
                    await deactivate(name)
            except Exception as exc:  # 工具开关是增强项，失败不影响插件主功能
                logger.debug(
                    f"[{PLUGIN_NAME}] 同步 AI 工具 {name} 状态失败（忽略）: {exc}"
                )

    def _llm_tool_ready(self, kind: str) -> str | None:
        """工具是否可用；不可用时返回一句可直接转述的说明。"""
        if not self.settings.llm_enabled:
            return "ℹ️ AI 工具未启用：请管理员在插件配置的「AI 工具」里打开总开关"
        allowed = {
            "search": self.settings.llm_search,
            "download": self.settings.llm_download,
            "ranking": self.settings.llm_ranking,
        }.get(kind, False)
        if not allowed:
            labels = {"search": "搜索", "download": "下载", "ranking": "榜单"}
            return f"ℹ️ 管理员关闭了 AI 的{labels.get(kind, '这项')}能力"
        return None

    @staticmethod
    def _tool_session(event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "")

    def _tool_pack_format(self, raw: str) -> tuple[str | None, str | None]:
        """把工具传的格式词收成规范格式；不认识就返回错误文案。"""
        value = (raw or "").strip().lower()
        if not value:
            return None, None
        fmt = PACK_FORMAT_ALIASES.get(value)
        if fmt is None:
            return None, f"❌ 不认识的格式：{raw}；可用 {' / '.join(PACK_FORMATS)}"
        return fmt, None

    def _tool_chapters(
        self, raw: str
    ) -> tuple[str | None, ChapterSpec | None, str | None]:
        """解析工具传的章节范围；空表示沿用配置默认。"""
        text = (raw or "").strip()
        if not text:
            return None, None, None
        try:
            spec = ChapterSpec.parse(text)
        except ChapterError as exc:
            return None, None, f"❌ {exc}"
        return spec.text, spec, None

    def _resolve_tool_target(
        self, target: str, channel_hint: str = ""
    ) -> tuple[BaseChannel, str] | str:
        """把工具的 target 解析成（渠道, 规范 ID）；解析不了返回错误文案。"""
        raw = (target or "").strip()
        if not raw:
            return "❌ 需要作品链接，或「渠道:ID」形式的作品 ID"
        if channel_hint and not raw.startswith(("http://", "https://")):
            channel = self._commands.get(channel_hint.strip().lower())
            if channel is None:
                return f"❌ 没有这个渠道：{channel_hint}"
            try:
                channel.ensure_available()
                return channel, channel.normalize_id(raw)
            except PluginError as exc:
                return f"❌ {exc}"
        resolved = resolve_link(self.channels, raw)
        if resolved is not None:
            channel, comic_id = resolved
            try:
                channel.ensure_available()
                return channel, channel.normalize_id(comic_id)
            except PluginError as exc:
                return f"❌ {exc}"
        head, sep, rest = raw.partition(":")
        if sep and rest.strip():
            channel = self._commands.get(head.strip().lower())
            if channel is None:
                return f"❌ 没有这个渠道：{head.strip()}"
            try:
                channel.ensure_available()
                return channel, channel.normalize_id(rest.strip())
            except PluginError as exc:
                return f"❌ {exc}"
        head, sep, rest = raw.partition(" ")
        if sep and rest.strip() and head.strip().lower() in self._commands:
            channel = self._commands[head.strip().lower()]
            try:
                channel.ensure_available()
                return channel, channel.normalize_id(rest.strip())
            except PluginError as exc:
                return f"❌ {exc}"
        return (
            "❌ 裸 ID 判断不了站点：请给完整作品链接，或写成「渠道:ID」"
            "（如 jmcomic:123456）"
        )

    def _obvious_download_intent(self, event: AstrMessageEvent) -> bool:
        """用户是否明确要求下载：读原始消息，而不是信任模型的判断。"""
        text = str(getattr(event, "message_str", "") or "")
        if not text:
            return False
        compact = text.replace(" ", "")
        if any(word in compact for word in LLM_DOWNLOAD_NEGATIONS):
            return False
        return any(word in compact for word in LLM_DOWNLOAD_WORDS)

    def _tool_should_skip_confirm(self, event: AstrMessageEvent) -> bool:
        if not self.settings.llm_require_confirm:
            return True
        return bool(
            self.settings.llm_skip_confirm_when_obvious
            and self._obvious_download_intent(event)
        )

    def _start_background_download(
        self, event: AstrMessageEvent, item: PreparedDownload
    ) -> bool:
        """把已确认的下载交给后台任务；返回是否成功受理。"""
        channel = self.channels.get(item.channel_name)
        if channel is None or not channel.enabled:
            return False
        chapter_spec = (
            self._chapter_spec(item.chapter_text)
            if item.chapter_text
            else self._default_chapter_spec()
        )
        task = asyncio.create_task(
            self._pump_background_download(
                event, channel, item.comic_id, item.pack_format, chapter_spec
            )
        )
        self._tool_tasks.add(task)
        task.add_done_callback(self._tool_tasks.discard)
        return True

    async def _pump_background_download(
        self,
        event: AstrMessageEvent,
        channel: BaseChannel,
        comic_id: str,
        pack_format: str | None,
        chapter_spec: ChapterSpec | None,
    ) -> None:
        """消费 `_run_download` 的结果并逐条发出，供 AI 工具的后台任务使用。"""
        try:
            async for result in self._run_download(
                event, channel, comic_id, pack_format, chapter_spec
            ):
                try:
                    await event.send(result)
                except Exception as exc:  # 单条发送失败不该中断整个下载
                    logger.warning(
                        f"[{PLUGIN_NAME}] AI 下载结果发送失败（继续）: {exc}"
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 后台任务兜底：记日志，并尽量告诉用户这次没成
            logger.error(f"[{PLUGIN_NAME}] AI 后台下载异常: {exc}")
            try:
                await event.send(
                    event.plain_result("❌ 这次下载出错了：没能完成，请重新发起")
                )
            except Exception as send_exc:  # 连报错都发不出去时只留日志
                logger.warning(f"[{PLUGIN_NAME}] AI 下载报错消息发送失败: {send_exc}")

    def _prepare_tool_download(
        self,
        event: AstrMessageEvent,
        channel: BaseChannel,
        comic_id: str,
        pack_format: str | None,
        chapter_text: str | None,
    ) -> str:
        """统一完成准入/黑名单校验，再按需要确认还是直接受理。

        LLM 工具不继承命令权限，所以这里自己执行会话准入（白/黑名单）与作品黑名单；
        这是本插件唯一的权限口径，管理员也可以在配置里把白名单收紧。
        """
        session_id = self._tool_session(event)
        denied = self.guard.check_session(session_id)
        if denied:
            return denied
        blocked = self._blacklist_notice(channel, comic_id, ID_BLACKLIST_ACTION_DOWNLOAD)
        if blocked:
            return blocked
        item = self.pending.add(
            session_id,
            channel.name,
            channel.display_name,
            comic_id,
            pack_format,
            chapter_text,
        )
        if self._tool_should_skip_confirm(event):
            self.pending.take(session_id, item.token)
            if not self._start_background_download(event, item):
                return "❌ 该渠道已被关闭，请换一个渠道或重新发起"
            return (
                f"✅ 已受理：{item.summary()}"
                "（后台下载中，完成后直接发文件；要停就发 /comic stop）"
            )
        return (
            f"准备下载：{item.summary()}\n"
            f"确认令牌：{item.token}（{self.settings.llm_confirm_ttl} 秒内有效）\n"
            "请让用户确认后，用 comic_confirm 传这个令牌。"
        )

    @filter.llm_tool("comic_search")
    async def llm_comic_search(
        self, event: AstrMessageEvent, keyword: str = "", channel: str = ""
    ) -> str:
        """按关键词搜索漫画，返回带序号的候选列表，供随后按序号下载。

        只有在用户明确要求「搜索 / 找一下 / 看看有什么」时才调用；用户只是贴链接或
        闲聊时不要调用。结果会写入本会话列表，序号可直接用于 comic_download_index。

        Args:
            keyword(string): 搜索关键词，支持 tag:xxx -tag:yyy 语法。
            channel(string): 可选，只搜某个渠道（jmcomic/nhentai/picacg/hanime1/wnacg/ehentai），留空搜全部。
        """
        missing = self._llm_tool_ready("search")
        if missing:
            return missing
        session_id = self._tool_session(event)
        denied = self.guard.check_session(session_id)
        if denied:
            return denied
        keyword = " ".join((keyword or "").split())
        if not keyword:
            return "请给出要搜索的关键词。"
        if len(keyword) > SEARCH_MAX_KEYWORD_LENGTH:
            return f"❌ 搜索条件太长了，最多 {SEARCH_MAX_KEYWORD_LENGTH} 个字符"
        try:
            query = self.search_service.parse_query(keyword)
        except SearchQueryError as exc:
            return f"❌ {exc}"
        if query.empty:
            return "❌ 只有排除条件不构成一次搜索：请再给一个关键词或正向前缀"
        cooling = self.search_service.begin(session_id)
        if cooling:
            return cooling
        if channel:
            target = self._commands.get(channel.strip().lower())
            if target is None:
                return f"❌ 没有这个渠道：{channel}"
            try:
                target.ensure_available()
            except PluginError as exc:
                return f"❌ {exc}"
            if not target.supports_search:
                return f"❌ {target.display_name} 暂不支持搜索"
            outcome = await self.search_service.search_one(target, query)
            rendered = await self.search_service.render_one(
                outcome, query, session_id
            )
        else:
            if not self.search_service.searchable():
                return "❌ 当前没有支持搜索的渠道"
            outcomes = await self.search_service.search_all(query)
            rendered = await self.search_service.render_all(
                outcomes, query, session_id
            )
        entries = self.search_service.preview_entries(
            session_id, max(1, self.settings.llm_max_results)
        )
        if not entries:
            return rendered or f"🔎 没有找到「{keyword}」的结果，换个关键词再试。"
        lines = [f"找到 {len(entries)} 条结果（回复序号即可下载）："]
        for index, (channel_name, item) in enumerate(entries, start=1):
            display = getattr(self.channels.get(channel_name), "display_name", channel_name)
            author = f"，{item.author}" if item.author else ""
            lines.append(
                f"{index}. [{display}] {item.display_title}（ID {item.comic_id}{author}）"
            )
        lines.append("要下载时把序号或作品链接告诉我即可。")
        return "\n".join(lines)

    @filter.llm_tool("comic_download")
    async def llm_comic_download(
        self,
        event: AstrMessageEvent,
        target: str = "",
        pack_format: str = "",
        chapters: str = "",
        channel: str = "",
    ) -> str:
        """准备下载一本漫画。支持完整作品链接，或「渠道:ID」（如 jmcomic:123456）。

        本工具可能只做校验并返回确认令牌，不会立刻下载；用户确认后再调用
        comic_confirm(token) 才真正开始。只有用户明确要求下载时才调用；聊天里出现
        链接但没让你下载时不要调用。裸数字判断不了站点，请优先用链接或「渠道:ID」。

        Args:
            target(string): 作品链接，或「渠道:ID」形式。
            pack_format(string): 可选，zip/pdf/long_img/none，留空用全局配置。
            chapters(string): 可选，章节范围，如 1-20、最新5；留空用配置默认。
            channel(string): 可选，target 是裸 ID 时用它指定渠道（jmcomic/nhentai/picacg/hanime1/wnacg/ehentai）。
        """
        missing = self._llm_tool_ready("download")
        if missing:
            return missing
        resolved = self._resolve_tool_target(target, channel)
        if isinstance(resolved, str):
            return resolved
        channel_obj, comic_id = resolved
        fmt, error = self._tool_pack_format(pack_format)
        if error:
            return error
        chapter_text, _chapter_spec, error = self._tool_chapters(chapters)
        if error:
            return error
        return self._prepare_tool_download(
            event, channel_obj, comic_id, fmt, chapter_text
        )

    @filter.llm_tool("comic_download_index")
    async def llm_comic_download_index(
        self, event: AstrMessageEvent, index: int = 0
    ) -> str:
        """下载上一次搜索列表里的第 N 本；同样可能先要确认，需再用 comic_confirm。

        序号从 1 开始，来自最近的 comic_search 结果。只有用户明确要求下载某一本时
        才调用；用户没指定哪本时不要猜。

        Args:
            index(number): 列表序号，从 1 开始。
        """
        missing = self._llm_tool_ready("download")
        if missing:
            return missing
        session_id = self._tool_session(event)
        resolved = self._resolve_index(session_id, str(int(index)))
        if resolved is None:
            hint = self._index_hint(session_id, str(int(index)), "comic")
            return hint or "❌ 序号无效或已过期：请先搜索，再按结果序号下载。"
        channel_obj, comic_id = resolved
        return self._prepare_tool_download(event, channel_obj, comic_id, None, None)

    @filter.llm_tool("comic_confirm")
    async def llm_comic_confirm(
        self, event: AstrMessageEvent, token: str = ""
    ) -> str:
        """确认并开始一个已准备的下载。仅在用户明确同意后调用。

        下载在后台进行，工具会立即返回「已受理」，完成后插件直接把文件发到会话。

        Args:
            token(string): comic_download / comic_download_index 返回的确认令牌。
        """
        missing = self._llm_tool_ready("download")
        if missing:
            return missing
        session_id = self._tool_session(event)
        denied = self.guard.check_session(session_id)
        if denied:
            return denied
        item = self.pending.take(session_id, token)
        if item is None:
            return "❌ 确认令牌无效或已过期：请重新发起下载。"
        channel = self.channels.get(item.channel_name)
        if channel is None or not channel.enabled:
            return "❌ 这个下载渠道已被关闭：请重新发起或换一个渠道。"
        blocked = self._blacklist_notice(
            channel, item.comic_id, ID_BLACKLIST_ACTION_DOWNLOAD
        )
        if blocked:
            return blocked
        if not self._start_background_download(event, item):
            return "❌ 后台任务没能启动：请重试。"
        return (
            f"✅ 已受理：{item.summary()}"
            "（后台下载中，完成后直接发文件；要停就发 /comic stop）"
        )

    # ==================== 搜图流程 ====================

    async def _handle_image_search(
        self, event: AstrMessageEvent, args: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic 搜图 [严格]`：以图搜图，命中后直接给出可发送的下载指令。

        与关键词搜索分开：它只向搜图服务要一次结果，不触碰任何渠道的搜索接口，
        产物是「作品 ID + 现成命令」，下载仍走既有的渠道 → 任务 → 打包链路。
        """
        if not self.settings.image_search_enabled:
            yield event.plain_result(
                "❌ 搜图未启用：请在插件配置的「搜图」里打开「启用搜图」"
            )
            return
        strict = self.settings.image_search_strict
        for token in (args or "").split():
            lowered = token.lower()
            if lowered in IMAGE_STRICT_WORDS:
                strict = True
            elif lowered in IMAGE_NORMAL_WORDS:
                strict = False
        candidates = collect_image_refs(event)
        if not candidates:
            yield event.plain_result(
                "❌ 搜图要附图：先发一张截图再发 /comic 搜图，"
                "或引用一条含图片的消息后发 /comic 搜图\n"
                "用法：/comic 搜图 [严格]"
            )
            return
        # 进度按「进度提示」配置来：贴表情的部署不该再额外弹一条开始消息；
        # 只有选了「文本进度」才发这一条（贴不上表情时保持安静，与下载路径同一套口径）
        use_reaction, use_text = await self._begin_progress(event)
        if use_text:
            await event.send(event.plain_result("🔍 正在以图搜图，请稍等…"))
        image = await self._first_image_bytes(candidates)
        if not image:
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result(
                "❌ 图片获取失败：消息里的图片引用都解析不了（链接可能已过期）"
            )
            return
        try:
            payload = await ImageSearchClient(self.settings).search(image, strict=strict)
        except ImageSearchError as exc:
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result(f"❌ {exc}")
            return
        hits, elapsed = normalize_hits(payload)
        selected = select_hits(hits, self.settings)
        found = len({hit.subject for hit in hits})
        if use_reaction:
            await self._react(event, "done" if selected else "fail")
        indexed = self._remember_image_hits(event, selected)
        report = render_report(
            selected,
            elapsed=elapsed,
            strict=strict,
            command_for=self._download_command_for,
            settings=self.settings,
            dropped=max(0, found - len(selected)),
            title_limit=self.settings.image_search_title_limit,
        )
        if indexed:
            numbers = "、".join(f"/comic {i}" for i in range(1, min(indexed, 3) + 1))
            tail = "…" if indexed > 3 else ""
            report += f"\n也可以回序号下：{numbers}{tail}（引用这条结果只回数字也行）"
        yield event.plain_result(report)

    def _remember_image_hits(
        self, event: AstrMessageEvent, hits: list[ImageSearchHit]
    ) -> int:
        """把搜图命中等价成一次搜索结果，让「回序号下载」照常可用。

        序号必须与展示顺序严格一致，所以只在**每条命中都能落到已启用渠道**时登记：
        部分命中没有对应渠道时宁可不登记，也不要让 /comic 1 下到列表里第 2 本。

        Returns:
            登记成功的序号条数；未登记时返回 0（调用方据此决定要不要提「回序号」）。
        """
        items = [
            SearchItem(
                channel=hit.channel,
                comic_id=hit.comic_id,
                title=hit.display_title,
                # 页数一并带进会话：回序号下载后再翻页/看列表时，这一本不用重新补
                page_count=hit.page_count,
            )
            for hit in hits
            if hit.channel and hit.channel in self.channels
        ]
        if not items or len(items) != len(hits):
            return 0
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        if not self.search_service.remember_items(session_id, items, query_text="搜图"):
            return 0
        self._mark_index_source(session_id, "search")
        return len(items)

    async def _first_image_bytes(self, candidates: list[str]) -> bytes | None:
        """按候选顺序取第一份可用的图片二进制。"""
        for ref in candidates:
            data = await resolve_image_bytes(
                ref, timeout=float(self.settings.image_search_timeout)
            )
            if data:
                return data
        return None

    def _download_command_for(self, hit: ImageSearchHit) -> str:
        """把搜图命中翻译成可直接发送的下载指令；本插件没有对应渠道时返回空串。"""
        channel = self.channels.get(hit.channel) if hit.channel else None
        if channel is None:
            return ""
        return f"/{channel.display_command} {hit.comic_id}"

    # ==================== 搜索流程 ====================

    async def _handle_search(
        self,
        event: AstrMessageEvent,
        channel: BaseChannel | None,
        keyword: str,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic sou` 搜全部渠道，`/jm sou` 只搜一个渠道。

        聚合搜索由 SearchService 给每个渠道单独计时：慢渠道到点记为「已跳过」，
        其余结果照常返回，不会出现「一个渠道卡住整条命令一直转」。
        """
        if not self.settings.search_enabled:
            yield event.plain_result(
                "❌ 搜索未启用：请在插件配置的「搜索」里打开「启用搜索」"
            )
            return

        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        denied = self.guard.check_session(session_id)
        if denied:
            yield event.plain_result(denied)
            return

        keyword = (keyword or "").strip()
        if not keyword:
            yield event.plain_result(self._search_usage(channel))
            return

        if len(keyword) > SEARCH_MAX_KEYWORD_LENGTH:
            yield event.plain_result(
                f"❌ 搜索条件太长了，最多 {SEARCH_MAX_KEYWORD_LENGTH} 个字符"
            )
            return

        try:
            query = self.search_service.parse_query(keyword)
        except SearchQueryError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        if query.empty:
            yield event.plain_result(
                "❌ 只有排除条件不构成一次搜索：请再给一个关键词或正向前缀，"
                "例如 /comic sou tag:巨乳 -tag:NTR"
            )
            return

        cooling = self.search_service.begin(session_id)
        if cooling:
            yield event.plain_result(cooling)
            return

        searchable: list[BaseChannel] = []
        if channel is not None:
            try:
                channel.ensure_available()
            except PluginError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            if not channel.supports_search:
                yield event.plain_result(
                    f"❌ {channel.display_name} 暂不支持搜索"
                )
                return
        else:
            searchable = self.search_service.searchable()
            if not searchable:
                yield event.plain_result(
                    "❌ 当前没有支持搜索的渠道；可以先用 /comic site 到站内搜作品、找 ID"
                )
                return

        # 搜索与下载共用同一套进度设置：能贴表情就贴（❤️ 搜索中 → OK / 🔨），
        # 贴不上（私聊、协议端不支持）或选了文本进度时，改发文字进度。
        use_reaction, use_text = await self._begin_progress(event)
        result_state = "fail"
        try:
            if channel is not None:
                if use_text:
                    yield event.plain_result(
                        f"🔎 正在搜索 {channel.display_name}「{query.raw}」…"
                    )
                outcome = await self.search_service.search_one(channel, query)
                result_state = "fail" if outcome.error else "ok"
                if outcome.page is not None and not outcome.page.empty:
                    self._mark_index_source(session_id, "search")
                yield event.plain_result(
                    await self.search_service.render_one(outcome, query, session_id)
                )
                return

            try:
                if use_text:
                    yield event.plain_result(
                        f"🔎 正在搜索 {len(searchable)} 个渠道「{query.raw}」…"
                    )
                outcomes = await self.search_service.search_all(
                    query,
                    on_progress=(
                        self._search_progress_callback(event) if use_text else None
                    ),
                )
            except PluginError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            # 只要有一个渠道正常返回就算完整跑完；全部超时/报错才贴失败
            result_state = (
                "ok" if any(not outcome.error for outcome in outcomes) else "fail"
            )
            if any(
                outcome.page is not None and not outcome.page.empty
                for outcome in outcomes
            ):
                self._mark_index_source(session_id, "search")
            yield event.plain_result(
                await self.search_service.render_all(outcomes, query, session_id)
            )
        finally:
            if use_reaction:
                await self._react(event, "done" if result_state == "ok" else "fail")

    def _search_usage(self, channel: BaseChannel | None) -> str:
        """搜索用法提示：前缀写法、引号规则与一个组合示例。"""
        prefix_hint = (
            "类型前缀：tag:标签 author:作者 actor:角色 work:作品 "
            "parody:原作 group:社团 language:语言\n"
            "前缀前加 - 表示排除；值含空格时用引号，如 tag:\"big breasts\""
        )
        if channel is not None:
            hint = channel.display_command
            return (
                f"用法：/{hint} sou <关键词>\n"
                f"{prefix_hint}\n"
                f"示例：/{hint} sou tag:巨乳 -tag:NTR 堕落"
            )
        searchable = self.search_service.searchable()
        names = "、".join(
            f"/{item.display_command}" for item in searchable
        ) or "（没有支持搜索的渠道）"
        return (
            "用法：/comic sou <关键词>（一次搜索所有支持搜索的渠道）\n"
            f"{prefix_hint}\n"
            f"可搜索的渠道：{names}\n"
            "也可以只搜一个：/<渠道命令> sou <关键词>\n"
            "示例：/comic sou tag:巨乳 -tag:NTR 堕落"
        )

    async def _handle_turn_page(
        self, event: AstrMessageEvent, step: int
    ) -> AsyncGenerator[MessageEventResult, None]:
        """翻上一页/下一页；翻的是本会话最近一次搜索，与敲的是哪个命令无关。"""
        if not self.settings.search_enabled:
            yield event.plain_result(
                "❌ 搜索未启用：请在插件配置的「搜索」里打开「启用搜索」"
            )
            return

        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        denied = self.guard.check_session(session_id)
        if denied:
            yield event.plain_result(denied)
            return

        # 榜单与搜索共用「上一页/下一页」：翻的是本会话最近一次出列表的那个
        if (
            self._index_source.get(session_id) == "ranking"
            and self.ranking_service.session_active(session_id)
        ):
            async for item in self._turn_ranking_page(event, step):
                yield item
            return

        # 翻页也归在搜索流程里：本地缓冲够翻时一瞬完成，去上游取下一页时才需要提示
        use_reaction, use_text = await self._begin_progress(event)
        result_state = "fail"

        async def on_fetch() -> None:
            if not use_text:
                return
            try:
                await event.send(
                    MessageChain([Comp.Plain("📄 正在从上游取下一页结果…")])
                )
            except Exception as exc:  # 进度发不出去不影响翻页本身
                logger.debug(f"[{PLUGIN_NAME}] 发送翻页进度失败（忽略）: {exc}")

        try:
            text = await self.search_service.turn_page(
                session_id, step, on_fetch=on_fetch
            )
            if text is None:
                yield event.plain_result(
                    "❌ 没有可翻页的搜索结果（可能已过期）："
                    "先用 /comic sou <关键词> 或 /<渠道命令> sou <关键词> 搜一次"
                )
                return
            result_state = "ok"
            self._mark_index_source(session_id, "search")
            yield event.plain_result(text)
        finally:
            if use_reaction:
                await self._react(event, "done" if result_state == "ok" else "fail")

    # ==================== 排行榜流程 ====================

    async def _handle_ranking(
        self,
        event: AstrMessageEvent,
        channel: BaseChannel | None,
        args: str,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic 排行 [时间窗]` 聚合所有渠道，`/<渠道> 排行 [时间窗]` 只看一个渠道。

        榜单与搜索是两条平行链路：不共享关键词解析，也不共享会话——只有「回序号下载」
        与「上一页/下一页」两句入口是共用的，靠 `_index_source` 记住最近一次的列表是谁出的。
        """
        if not self.settings.ranking_enabled:
            yield event.plain_result(
                "❌ 排行榜未启用：请在插件配置的「排行榜」里打开「启用排行榜」"
            )
            return

        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        denied = self.guard.check_session(session_id)
        if denied:
            yield event.plain_result(denied)
            return

        token = " ".join((args or "").split())
        board = self.settings.ranking_default_board
        if token:
            parsed = parse_board(token)
            if parsed is None:
                yield event.plain_result(self._ranking_usage(channel, unknown=token))
                return
            board = parsed

        targets: list[BaseChannel]
        if channel is not None:
            try:
                channel.ensure_available()
            except PluginError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            if not channel.supports_ranking:
                yield event.plain_result(f"❌ {channel.display_name} 暂不支持排行榜")
                return
            # 缺档不拦：由 ranking_service 自动改看最近的一档，并在结果里说明
            targets = [channel]
        else:
            targets = self.ranking_service.rankable()
            if not targets:
                yield event.plain_result(
                    "❌ 当前没有支持排行榜的渠道：请先在插件配置里启用渠道"
                )
                return

        cooling = self.ranking_service.begin(session_id)
        if cooling:
            yield event.plain_result(cooling)
            return

        use_reaction, use_text = await self._begin_progress(event)
        result_state = "fail"
        try:
            if use_text:
                names = "、".join(item.display_name for item in targets)
                yield event.plain_result(
                    f"🏆 正在取{board_label(board)}：{names}…"
                )
            result = await self.ranking_service.run(session_id, channel, board)
            if result.count:
                result_state = "ok"
                self._mark_index_source(session_id, "ranking")
            async for item in self._deliver_ranking(event, result):
                yield item
        finally:
            if use_reaction:
                await self._react(event, "done" if result_state == "ok" else "fail")

    async def _turn_ranking_page(
        self, event: AstrMessageEvent, step: int
    ) -> AsyncGenerator[MessageEventResult, None]:
        """翻榜单的上一页/下一页（榜单与搜索共用同一句「下一页」）。"""
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        use_reaction, use_text = await self._begin_progress(event)
        result_state = "fail"
        try:
            if use_text:
                yield event.plain_result("📄 正在取下一页榜单…")
            turn = await self.ranking_service.turn_page(session_id, step)
            if turn.result is None:
                yield event.plain_result(
                    turn.message
                    or "❌ 没有可翻页的榜单（可能已过期）：先发 /comic 排行 看一次"
                )
                return
            result_state = "ok"
            self._mark_index_source(session_id, "ranking")
            async for item in self._deliver_ranking(event, turn.result):
                yield item
        finally:
            if use_reaction:
                await self._react(event, "done" if result_state == "ok" else "fail")

    async def _deliver_ranking(
        self, event: AstrMessageEvent, result: RankingResult
    ) -> AsyncGenerator[MessageEventResult, None]:
        """按配置发文字版与图片版；图片被平台拦下时整张重糊再发一次。"""
        output = self.settings.ranking_output
        if output in ("text", "both"):
            yield event.plain_result(result.text)

        if output not in ("image", "both"):
            return
        if output == "image" and result.warnings:
            # 只出图时，失败与降级说明不在任何一条消息里，单独补一句
            yield event.plain_result(result.warnings)
        if not result.pages:
            return
        if not cjk_available():
            note = (
                "⚠️ 没有可用的中文字体，榜单图片版画不出来"
                "（把 Noto Sans SC 之类的中文字体放进插件目录的 fonts/ 即可）"
            )
            yield event.plain_result(
                note if output == "both" else note + chr(10) * 2 + result.text
            )
            return

        label = board_label(result.board)
        # 卡片上的名次与文字版、与「回序号」用的是同一套数字：序号从 result.start_index 起，
        # 而卡片按 0 基偏移画（画的时候 +1），所以第一张的偏移是 start_index - 1
        start_offset = max(0, result.start_index - 1)

        # 最后一页不该再画「看后面的名次」：卡片上的提示与文字版要同一套判断
        more_hint = "看后面的名次：/comic 下一页"

        if result.aggregate and len(result.pages) > 1:
            # 聚合榜：各渠道拼进同一张图（超长时按渠道拆成几张），序号接着往下排
            first = result.start_index
            cards = await self.ranking_card.render_combined(
                result.pages,
                board_label=label,
                page_number=result.page,
                start_index=start_offset,
                download_hint=f"下载：回序号，如 /comic {first}",
                nav_hint=(
                    more_hint
                    if any(page.has_more for _, page in result.pages)
                    else ""
                ),
            )
            for note in dict.fromkeys(card.note for card in cards if card.note):
                yield event.plain_result(f"ℹ️ {note}")
            for card in cards:
                async for item in self._deliver_card(event, card, "全渠道榜单图"):
                    yield item
            return

        offset = 0
        for channel, page in result.pages:
            command = f"/{channel.display_command}"
            first = result.start_index + offset
            card = await self.ranking_card.render(
                channel,
                page,
                board_label=label,
                page_number=result.page,
                start_index=start_offset + offset,
                download_hint=f"下载：回序号，如 {command} {first}",
                nav_hint=more_hint if page.has_more else "",
            )
            offset += len(page.items)
            if card is None:
                continue
            if card.note:
                yield event.plain_result(f"ℹ️ {channel.display_name}：{card.note}")
            async for item in self._deliver_card(event, card, channel.display_name):
                yield item

    async def _deliver_card(
        self, event: AstrMessageEvent, card: CardResult, label: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """发一张榜单图；被平台拦下时整张重糊再发一次，仍发不出去就跳过。"""
        if await self._send_card(event, card):
            return
        if not (self.settings.cover_censor and self.settings.cover_retry_strong):
            yield event.plain_result(f"⚠️ {label} 的榜单图被平台拦下，已跳过")
            return
        strong = await self.ranking_card.reinforce(card)
        if await self._send_card(event, strong):
            yield event.plain_result(f"ℹ️ {label}：{strong.note}")
        else:
            yield event.plain_result(
                f"⚠️ {label} 的榜单图整张重糊后仍未被平台接受，已跳过"
            )

    async def _send_card(self, event: AstrMessageEvent, card: CardResult) -> bool:
        """直接发一张榜单图，返回是否发送成功。

        走 ``event.send`` 而不是 ``yield``：平台审核会「收下但不投递」，只有自己发才拿得到
        异常，据此决定要不要整张重糊再试一次。
        """
        try:
            await event.send(
                MessageChain([Comp.Image.fromFileSystem(str(card.path))])
            )
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 榜单图发送失败: {exc}")
            return False
        return True

    # ---- 序号路由：搜索与榜单共用「回序号下载」 ----
    def _index_order(self, session_id: str) -> list[str]:
        """先问最近一次出列表的服务，再问另一个。"""
        latest = self._index_source.get(session_id, "")
        return ["ranking", "search"] if latest == "ranking" else ["search", "ranking"]

    def _mark_index_source(self, session_id: str, source: str) -> None:
        """记下这次列表是谁出的：下一个裸数字该按谁的序号解释。"""
        if not session_id:
            return
        self._index_source[session_id] = source
        if len(self._index_source) > 1024:
            self._index_source = {
                key: value
                for key, value in self._index_source.items()
                if self.search_service.session_active(key)
                or self.ranking_service.session_active(key)
            }

    def _resolve_index(
        self, session_id: str, token: str
    ) -> tuple[BaseChannel, str] | None:
        for source in self._index_order(session_id):
            found = (
                self.ranking_service.resolve_index(session_id, token)
                if source == "ranking"
                else self.search_service.resolve_index(session_id, token)
            )
            if found is not None:
                return found
        return None

    def _index_hint(self, session_id: str, token: str, command: str = "comic") -> str | None:
        for source in self._index_order(session_id):
            hint = (
                self.ranking_service.index_hint(session_id, token, command)
                if source == "ranking"
                else self.search_service.index_hint(session_id, token, command)
            )
            if hint:
                return hint
        return None

    def _ranking_usage(self, channel: BaseChannel | None = None, unknown: str = "") -> str:
        """榜单用法提示：时间窗取值、省略时的默认值，以及一个具体例子。"""
        head = f"❌ 认不出「{unknown}」是哪一档榜单" + "\n" if unknown else ""
        boards = "、".join(board_label(item) for item in RANKING_BOARDS)
        command = f"/{channel.display_command}" if channel is not None else "/comic"
        return (
            f"{head}用法：{command} 排行 [时间窗]，时间窗可省略"
            f"（默认{board_label(self.settings.ranking_default_board)}）\n"
            f"时间窗：{boards}（也认 今日 / 本周 / 本月 / 全部）\n"
            f"例：{command} 排行 日榜、{command} rank week\n"
            "看后面的名次：/comic 下一页；下载：引用榜单回序号，或 /comic <序号>"
        )

    def _chapter_spec(self, raw: str | None) -> ChapterSpec | None:
        """把配置/重试记录里的章节范围还原成可用的范围；空或看不懂都按整本。

        配置层对「默认下载章节」已经校验过一遍，这里兜的是运行期被改坏、以及旧记录里
        留着旧写法这两种情况：宁可按整本下，也不要让一次笔误把所有下载挡死。
        """
        text = (raw or "").strip()
        if not text:
            return None
        try:
            return ChapterSpec.parse(text)
        except ChapterError:
            logger.warning(
                f"[{PLUGIN_NAME}] 章节范围「{text}」无法解析，本次按整本下载"
            )
            return None

    def _default_chapter_spec(self) -> ChapterSpec | None:
        """配置里的「默认下载章节」；留空表示整本。"""
        return self._chapter_spec(self.settings.chapter_default_range)

    async def _handle_chapter_list(
        self, event: AstrMessageEvent, channel: BaseChannel, comic_id: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """只列章节目录：让用户先看清有哪几章，再决定下哪几章。

        连载本动辄几百章，整本下既慢又占盘；目录本身只有几十行文字，所以这条路径
        不进任务链路、不占并发，也不记进 `/comic retry`。
        """
        if not channel.supports_chapters:
            yield event.plain_result(
                f"ℹ️ {channel.display_name} 的作品不分章节，直接 "
                f"/{channel.display_command} {comic_id} 下整本就好"
            )
            return

        use_reaction, _ = await self._begin_progress(event)
        try:
            entries = await channel.fetch_chapters(comic_id)
        except PluginError as exc:
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result(f"❌ 取章节目录失败：{exc}")
            return
        except Exception as exc:  # noqa: BLE001 - 渠道实现各异，统一转成一句话
            if use_reaction:
                await self._react(event, "fail")
            logger.warning(
                f"[{PLUGIN_NAME}] 取章节目录异常 {channel.name} {comic_id}: {exc}"
            )
            yield event.plain_result(
                "❌ 取章节目录失败：这个渠道暂时取不到章节清单，稍后再试"
            )
            return

        if not entries:
            yield event.plain_result("❌ 这本没有章节清单，直接下整本就好")
            return

        limit = max(0, self.settings.chapter_list_limit)
        shown = entries if limit <= 0 else entries[:limit]
        width = len(str(len(entries)))
        header = (
            f"📖 {channel.display_name} · {comic_id} · "
            f"共 {len(entries)} {channel.chapter_unit}"
        )
        lines = [header]
        for entry in shown:
            title = entry.title.strip()
            if len(title) > CHAPTER_TITLE_LIMIT:
                title = f"{title[:CHAPTER_TITLE_LIMIT]}…"
            pages = f"（{entry.pages}P）" if entry.pages else ""
            lines.append(f"{entry.index:0{width}d} {title}{pages}")
        if len(shown) < len(entries):
            lines.append(
                f"… 还有 {len(entries) - len(shown)} {channel.chapter_unit}没显示"
                "（管理员可在「章节清单显示上限」里调）"
            )
        lines.append("")
        lines.append(
            f"只下其中几章：/{channel.display_command} {comic_id} 章节 1-20"
            "（也认 3、100-、最新5、全部）"
        )
        lines.append(
            f"整本：/{channel.display_command} {comic_id}（不写「章节」）"
        )
        if use_reaction:
            await self._react(event, "done")
        yield event.plain_result("\n".join(lines))

    async def _handle_info_only(
        self, event: AstrMessageEvent, channel: BaseChannel, comic_id: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """只看信息：取作品元信息并回一段文字，不下载、不打包。

        与「只取封面」并列：都是「先看一眼再决定要不要下」。页数有多少写多少，
        标签只列前几条并标省略号，避免一屏放不下。
        """
        use_reaction, _ = await self._begin_progress(event)
        work_dir = self.temp_root / "info" / f"{channel.name}-{comic_id}"
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            meta = await channel.fetch_meta(comic_id, work_dir)
        except PluginError as exc:
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result(f"❌ 取信息失败：{exc}")
            return
        except Exception as exc:  # noqa: BLE001 - 渠道实现各异，统一转成一句话
            if use_reaction:
                await self._react(event, "fail")
            logger.warning(f"[{PLUGIN_NAME}] 取元信息异常 {channel.name} {comic_id}: {exc}")
            # 异常类型与原文只进日志：群成员看到 ClientConnectorError 之类也做不了什么
            yield event.plain_result("❌ 取信息失败：这个渠道暂时取不到作品信息，稍后再试")
            return
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

        # 体积：E-Hentai 这类渠道自己有真值就直接报，其余按「页数 × 单张体积」估算并标「约」。
        # 打开「抽样实测」时先真下前几张量一下，比固定值准；测不成也照样退回估算。
        # 抽样走自己的一条通道（`_sample_lock`），不进下载队列、也不占下载并发：
        # 「简介」本来就不排队，抽样更不该因为别人在下载而被顶掉或反过来拖慢下载
        async with self._sample_lock:
            await refine_with_samples(
                meta,
                self.settings,
                urls_for=getattr(channel, "sample_image_urls", None),
                size_of=getattr(channel, "sample_image_size", None),
            )
        lines = [f"📖 {channel.display_name} · {meta.display_title}"]
        if meta.author:
            lines.append(f"作者：{meta.author}")
        if meta.page_count:
            lines.append(f"页数：{meta.page_count}")
        size_text = size_line(meta, self.settings)
        if size_text:
            lines.append(f"体积：{size_text}")
        if meta.chapter_count > 1:
            lines.append(f"章节：{meta.chapter_count} 章")
        if meta.tags:
            lines.append(self._tag_line(meta.tags))
        lines.append(f"ID：{comic_id}")
        lines.append(f"下载：/{channel.display_command} {comic_id}")
        if use_reaction:
            await self._react(event, "done")
        yield event.plain_result("\n".join(lines))

    async def _handle_cover_only(
        self, event: AstrMessageEvent, channel: BaseChannel, comic_id: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """只取封面：向渠道要一张封面图，过与下载后封面同一套打码，然后只发图。

        不建下载任务、不打包、不占并发，也不记进 `/comic retry` —— 用户要的就是「先看
        一眼封面」，回头再决定要不要整本。
        """
        if not channel.supports_cover:
            yield event.plain_result(
                f"❌ {channel.display_name} 不支持只取封面；"
                f"要下整本请用 /{channel.display_command} {comic_id}"
            )
            return
        use_reaction, _ = await self._begin_progress(event)
        try:
            data = await channel.fetch_cover(comic_id)
        except Exception as exc:  # noqa: BLE001 - 渠道实现的异常类型不统一，统一转成一句话
            if use_reaction:
                await self._react(event, "fail")
            logger.warning(f"[{PLUGIN_NAME}] 取封面异常 {channel.name} {comic_id}: {exc}")
            yield event.plain_result("❌ 取封面失败：这个渠道暂时取不到封面，稍后再试")
            return
        if not data:
            if use_reaction:
                await self._react(event, "fail")
            reason = channel.cover_error or "渠道没有返回封面图"
            yield event.plain_result(f"❌ 取不到封面：{reason}")
            return
        try:
            result = await self.cover_service.prepare_from_bytes(
                data, channel=channel.name, comic_id=comic_id
            )
        except CoverCensorError as exc:
            # 开了打码却没打成：宁可一张都不发，也不能把没糊的图发出去
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result(f"❌ 封面未发送：{exc}")
            return
        except Exception as exc:  # noqa: BLE001 - 生成失败要给出原因而不是静默
            if use_reaction:
                await self._react(event, "fail")
            logger.warning(f"[{PLUGIN_NAME}] 封面生成失败 {channel.name} {comic_id}: {exc}")
            yield event.plain_result(
                "❌ 生成封面失败：这张封面图处理不了，整本下载不受影响"
            )
            return
        if result is None:
            if use_reaction:
                await self._react(event, "fail")
            yield event.plain_result("❌ 取不到封面：渠道返回的图片打不开")
            return
        sent_id = await self._send_cover(event, result)
        # 空串表示「发出去了但拿不到 id」：撤回已在后台定位（见 _send_cover），别在这里重发
        if sent_id:
            self._recall_cover_later(event, sent_id)
        # 只有开了打码才敢自动加糊：用户主动关掉打码时，不能再擅自把图糊掉
        if (
            sent_id is None
            and self.settings.cover_censor
            and self.settings.cover_retry_strong
        ):
            try:
                strong = await self.cover_service.reinforce(result)
            except Exception as exc:  # noqa: BLE001 - 补救失败只影响这一次
                logger.warning(f"[{PLUGIN_NAME}] 封面加强打码失败: {exc}")
                strong = None
            if strong is not None:
                sent_id = await self._send_cover(event, strong)
                if sent_id:
                    self._recall_cover_later(event, sent_id)
        if use_reaction:
            await self._react(event, "done" if sent_id is not None else "fail")
        if sent_id is None:
            yield event.plain_result(
                "❌ 封面发送失败：平台把这张图拦下了（图片审核收下但不投递），可打开「给封面打码」后再试"
            )

    async def _deliver_cover(
        self, event: AstrMessageEvent, outcome: DownloadOutcome
    ) -> AsyncGenerator[MessageEventResult, None]:
        """先发一张封面（可选打码），再发文件。

        封面是附加交付：出错只记日志、不补话术——用户真正要的是文件，不能被一张封面挡掉。
        封面说明（若开启）单独发一条，并且只在封面确实发出去之后才发，免得说明描述了一张
        用户根本没收到的图。
        """
        try:
            result = await self.cover_service.prepare(
                outcome.meta,
                outcome.source_dir,
                channel=outcome.meta.channel,
            )
        except CoverCensorError as exc:
            # 开了打码却没打成：宁可少发一张封面，也不能把没糊的图发出去
            logger.warning(f"[{PLUGIN_NAME}] 封面未发送：{exc}")
            yield event.plain_result(f"⚠️ 封面未发送：{exc}")
            return
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 生成封面失败（忽略）: {exc}")
            return

        if result is None:
            return

        message_id = await self._send_cover(event, result)
        if message_id is not None:
            if message_id:
                self._recall_cover_later(event, message_id)
            # 空串 = 发出去了但 id 在后台定位中（见 _send_cover），说明照发
            await self._send_cover_caption(event, outcome, result)
            return

        # 只有开了打码才敢自动加糊：用户主动关掉打码时，不能再擅自把图糊掉
        if not (self.settings.cover_censor and self.settings.cover_retry_strong):
            logger.warning(f"[{PLUGIN_NAME}] 封面未发送成功（平台拦截），本次跳过")
            return

        logger.warning(f"[{PLUGIN_NAME}] 封面被平台拦下，改用整张打码重发一次")
        try:
            strong = await self.cover_service.reinforce(result)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 封面加强打码失败（本次跳过）: {exc}")
            return
        # 重发的是降级版：说明要按新的打码结论重算，否则仍写着「局部打码」
        retry_id = await self._send_cover(event, strong)
        if retry_id is None:
            logger.warning(f"[{PLUGIN_NAME}] 封面整张打码后仍未被平台接受，本次跳过")
            return
        if retry_id:
            self._recall_cover_later(event, retry_id)
        await self._send_cover_caption(event, outcome, strong)

    async def _send_cover(
        self, event: AstrMessageEvent, result: CoverResult
    ) -> str | None:
        """直接发一张封面（只有图），返回这条消息的 id。

        走 ``event.send`` 而不是 ``yield``：只有自己发才拿得到失败（QQ 的图片审核
        会「收下但不投递」，AstrBot 只在 respond 阶段记一条 ERROR，插件侧无从补救）。

        Returns:
            str | None: 消息 id（协议端没给 id 时是空串，撤回据此跳过）；发送失败为 None。
        """
        chain: list[Any] = [Comp.Image.fromFileSystem(str(result.path))]
        try:
            resp = await event.send(MessageChain(chain))
        except Exception as exc:
            # 平台侧的拦截/网络失败都走这里：拿不到更精确的类型，交给调用方决定重发
            logger.warning(f"[{PLUGIN_NAME}] 封面发送失败: {exc}")
            return None

        message_id = extract_message_id(resp)
        # 撤回是唯一需要消息 id 的地方：关着就别为一个用不上的 id 多问协议端一次
        if not message_id and self.settings.cover_recall_seconds > 0:
            # 定位要在后台慢慢来（协议端回推有延迟、要重试几次），不能把后面的
            # 封面说明与文件投递堵在这里；认到之后自己排撤回。
            self.auto_recall.spawn(self._recall_cover_by_lookup(event, result.path))
            return ""
        return message_id

    async def _recall_cover_by_lookup(
        self, event: AstrMessageEvent, cover_path: Path
    ) -> None:
        """后台定位这张封面的消息 id，认到就排撤回；认不到就放过这次。"""
        message_id = await self._lookup_cover_message_id(event, cover_path)
        self._recall_cover_later(event, message_id)

    async def _lookup_cover_message_id(
        self, event: AstrMessageEvent, cover_path: Path | None = None
    ) -> str:
        """退路：``event.send`` 没把消息 id 交回来时，问协议端要最近几条消息认出这一条。

        认出「这一条」必须靠图片内容：机器人同一时间还会发视频、合并转发、群文件、
        日报图，只按「最后一条自己的消息」认会把它们当成封面撤掉。``cover_path``
        是刚发出去的那张图，用它算 md5 去对历史里的图片段。
        """
        call_action = _event_call_action(event)
        if call_action is None:
            return ""
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception as exc:  # 协议端没有 sender 时认不出来，就当这次撤回放弃
            logger.debug(f"[{PLUGIN_NAME}] 取发送者失败，跳过撤回消息定位: {exc}")
            return ""
        fingerprint = image_fingerprint(cover_path) if cover_path is not None else ""
        if not fingerprint:
            # 认不准是哪一张就不撤回：宁可这张留着，也不能删掉自己的别的消息
            logger.debug(f"[{PLUGIN_NAME}] 定时撤回：没有封面指纹，放弃定位")
            return ""
        group_id = _event_group_id(event)
        # 刚发出的消息不一定马上进历史（协议端回推有延迟）：没认到就再问一两次。
        # 只认图片内容对得上的那条，所以多问几次也不会把视频/合并转发当封面撤掉。
        for attempt, wait in enumerate(_RECALL_LOOKUP_WAITS):
            if wait:
                await asyncio.sleep(wait)
            found = await find_latest_self_message(
                call_action,
                group_id=group_id,
                user_id=sender_id,
                fingerprint=fingerprint,
            )
            if found:
                return found
            logger.debug(
                f"[{PLUGIN_NAME}] 定时撤回：第 {attempt + 1} 次没认到这张封面，稍后再试"
            )
        logger.debug(
            f"[{PLUGIN_NAME}] 定时撤回：{len(_RECALL_LOOKUP_WAITS)} 次都没在历史里认到这张封面"
        )
        return ""

    def _recall_cover_later(self, event: AstrMessageEvent, message_id: str) -> None:
        """给刚发出的封面排一次撤回；没开、没 id、协议端不支持时安静跳过。"""
        delay = self.settings.cover_recall_seconds
        if delay <= 0:
            return
        call_action = _event_call_action(event)
        if not message_id or call_action is None:
            # 同一个原因只提示一次：每条封面都刷一行只会把真正的问题淹掉
            if not self._recall_skip_logged:
                self._recall_skip_logged = True
                reason = (
                    "协议端不提供撤回能力（需要 OneBot / aiocqhttp 的 delete_msg）"
                    if call_action is None
                    else "认不出这条封面消息的 ID（发送返回里没有，历史里也没找到）"
                )
                logger.warning(f"[{PLUGIN_NAME}] ⚠️ {reason}，「封面自动撤回」本次不生效")
            return
        self.auto_recall.schedule(call_action, message_id, delay)
        logger.debug(f"[{PLUGIN_NAME}] 封面 {delay} 秒后自动撤回（消息 {message_id}）")

    async def _send_cover_caption(
        self, event: AstrMessageEvent, outcome: DownloadOutcome, result: CoverResult
    ) -> None:
        """封面说明单独发一条（开关关着时没有说明）；说明发不出去不影响封面本身。"""
        caption = self.cover_service.caption(outcome.meta, result)
        if not caption:
            return
        try:
            await event.send(MessageChain([Comp.Plain(caption)]))
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 封面说明发送失败（忽略）: {exc}")

    async def _deliver(
        self, event: AstrMessageEvent, outcome: DownloadOutcome
    ) -> AsyncGenerator[MessageEventResult, None]:
        sendable = outcome.sendable_path
        summary = self._format_outcome(outcome) if self.settings.show_result_summary else ""

        if sendable is None:
            # 仅本地保存模式没有文件可发，摘要关掉也要告诉用户落在哪里
            yield event.plain_result(summary or f"已保存到本地：{outcome.source_dir}")
            return

        if self.settings.pack_password and not outcome.pack.encrypted:
            # 兜底闸门：设了密码却没加密的文件绝不发出去。用户看到文件名里的密码段会当成
            # 别人打不开的文件，实际明文乱飞才是真正危险的那种失败
            logger.error(
                f"[{PLUGIN_NAME}] ❌ 设了密码但产物未加密，拒绝发送：{sendable}"
            )
            yield event.plain_result(
                "❌ 已设置打包密码，但这次的文件没能加密，按规则不发送。"
                "重发一次再试；一直这样请联系管理员看日志"
            )
            return

        neutral_name = self._neutral_file_name(outcome, sendable)
        upload = await self._upload_group_file(event, sendable, neutral_name)

        if upload is not None and upload.ok:
            # 群里已经出现这条文件消息了，不再补发文件；只用摘要说明结果
            note = ""
            if upload.used_fallback and neutral_name:
                note = f"（原标题含平台限制内容，群文件已改用 {neutral_name} 上传）"
            text = "\n".join(part for part in (summary, note) if part)
            if text:
                yield event.plain_result(text)
            return

        if upload is not None:
            # 群文件上传失败、换中性文件名重试也没成：把具体原因讲清楚，别再含糊地说「改为直接发文件」
            reason = upload.error or "未知原因"
            retried = (
                f"（已改用中性文件名 {neutral_name} 重试仍失败）" if neutral_name else ""
            )
            head = f"{summary}\n" if summary else ""
            yield event.plain_result(f"{head}⚠️ 群文件没传上去：{reason}{retried}")
            # 部分协议端「发文件消息」和「传群文件」是两条链路；这里再用中性名试一次直传。
            # 同源（如 QQ）时会再失败，只记日志，不重复刷屏。
            try:
                await event.send(
                    MessageChain(
                        [Comp.File(name=neutral_name or sendable.name, file=str(sendable))]
                    )
                )
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 群文件改用中性名直传也失败: {exc}")
            return

        # 不适用群文件（关闭 / 私聊 / 协议端不支持）：按原文件名直接发
        lines = [summary] if summary else []
        chain = [Comp.Plain("\n".join(lines))] if lines else []
        chain.append(Comp.File(name=sendable.name, file=str(sendable)))
        yield event.chain_result(MessageChain(chain).chain)

    def _neutral_file_name(self, outcome: DownloadOutcome, sendable: Path) -> str:
        """平台按文件名拦截时用的中性文件名：`[ID]` + 原扩展名（密码段已按模板保留）。"""
        base = (outcome.pack.safe_base or "").strip() or sendable.stem
        return f"{base}{sendable.suffix}" if base else sendable.name

    async def _upload_group_file(
        self, event: AstrMessageEvent, path: Path, fallback_name: str = ""
    ) -> GroupFileResult | None:
        """按配置把成品传进当前群的群文件；返回 None 表示这次不适用（关闭 / 私聊 / 协议端不支持）。

        第一次用原文件名；被平台按文件名拦截时，再用 `fallback_name`（中性名）重试一次。
        """
        if not self.settings.upload_to_group_file:
            return None
        if event.get_platform_name() not in _ONEBOT_PLATFORMS:
            logger.info(f"[{PLUGIN_NAME}] 当前协议端不支持群文件上传，跳过")
            return None
        group_id = _event_group_id(event)
        if not group_id:
            logger.debug(f"[{PLUGIN_NAME}] 私聊没有群文件，跳过上传")
            return None
        call_action = _event_call_action(event)
        if call_action is None:
            logger.info(f"[{PLUGIN_NAME}] 协议端没有 call_action，跳过群文件上传")
            return None

        result = await self.group_files.upload(
            call_action,
            group_id,
            path,
            self.settings.group_file_folder,
            self.settings.group_file_create_folder,
            path.name,
        )
        if result.ok:
            logger.info(
                f"[{PLUGIN_NAME}] 已上传群文件：{result.location} / {path.name}"
            )
            return result
        if fallback_name and fallback_name != path.name:
            logger.info(
                f"[{PLUGIN_NAME}] 群文件上传失败（{result.error}），改用中性文件名重试：{fallback_name}"
            )
            retry = await self.group_files.upload(
                call_action,
                group_id,
                path,
                self.settings.group_file_folder,
                self.settings.group_file_create_folder,
                fallback_name,
            )
            if retry.ok:
                retry.used_fallback = True
                logger.info(
                    f"[{PLUGIN_NAME}] 已用中性文件名上传群文件：{retry.location} / {fallback_name}"
                )
            return retry
        return result

    # ==================== 内部工具 ====================

    @staticmethod
    def _command_args(event: AstrMessageEvent) -> str:
        """取命令名之后的原始文本，供 `/jm sou 名字` 这类多词参数使用。

        AstrBot 的指令参数按空格切分，`cmd_xxx(comic_id: str)` 只会拿到第一个 token，
        `/jm sou 触手 少女` 会把关键词截成「sou」；因此这里直接读整条消息并剥掉命令名
        （命令名本身不含空格）。搜索关键词允许带空格，下载 ID/链接的解析仍按原逻辑走。
        """
        try:
            raw = event.get_message_str() or ""
        except Exception:  # 兼容实现了 message_str 但没有 getter 的事件对象
            raw = str(getattr(event, "message_str", "") or "")
        parts = raw.strip().split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    async def _react(self, event: AstrMessageEvent, status: str) -> bool:
        """按配置决定是否需要贴表情；关闭进度或选了文本进度时返回 False。"""
        if self.settings.progress_style != "emoji":
            return False
        return await set_progress_reaction(event, status)

    async def _begin_progress(self, event: AstrMessageEvent) -> tuple[bool, bool]:
        """贴「开始」表情，并决定这一次要不要发文本进度。

        返回 `(是否贴上了表情, 是否走文本进度)`。**只有明确选了「文本进度」才发文本**：
        贴表情模式贴不上时（私聊、协议端不支持、协议端回得慢）就安静收场——以前会
        自动退回文本，动辄几十张的下载变成四秒刷四条「下载中」，用户明明选的是贴表情。
        """
        use_reaction = await self._react(event, "start")
        return use_reaction, self.settings.progress_style == "text"

    async def _send_progress(
        self, event: AstrMessageEvent, text: str, hint: str = ""
    ) -> None:
        """发一条文本进度。两件事都不影响下载本身：

        - 节流：还没到 ``PROGRESS_MIN_INTERVAL`` 就先不发，下次回调报最新的那条；
        - 回包不等于送到：协议端收到请求后连回包都没给时，``call_action`` 会一直
          等到它的超时上限（AstrBot 配的是 180 秒）才抛错，以前这一等就是整条下载
          停在原地。回包超时就不再干等，进度跳过，下载继续。
        """
        if self._progress_last_sent:
            waited = time.monotonic() - self._progress_last_sent
            if waited < PROGRESS_MIN_INTERVAL:
                logger.debug(
                    f"[{PLUGIN_NAME}] {hint}：距上一条进度只过了 {waited:.1f} 秒，先不发"
                )
                return
        try:
            await asyncio.wait_for(
                event.send(MessageChain([Comp.Plain(text)])), timeout=_SEND_TIMEOUT
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[{PLUGIN_NAME}] {hint}发送超时（{_SEND_TIMEOUT:.0f} 秒没有回包），"
                "跳过这条进度"
            )
        except Exception as exc:  # 进度发不出去不影响下载本身
            logger.debug(f"[{PLUGIN_NAME}] {hint}发送失败（忽略）: {exc}")
        self._progress_last_sent = time.monotonic()

    def _search_progress_callback(
        self, event: AstrMessageEvent
    ) -> Callable[[int, int], Awaitable[None]]:
        """全渠道搜索的文本进度：渠道陆续返回时更新一句，避免刷屏。

        百分比每进 25% 才考虑发一句，最短间隔由 `_send_progress` 统一把关；搜索通常
        一两秒就结束，这样快搜索只会看到开始与结果两条，慢搜索才补进度。
        最后一个渠道结束时不再补一句，紧跟着就是结果消息。
        """
        box = {"last_pct": -1}

        async def on_progress(done: int, total: int) -> None:
            if total <= 0 or done >= total:
                return
            percent = int(done * 100 / total)
            if percent - box["last_pct"] < PROGRESS_STEP_PERCENT:
                return
            box["last_pct"] = percent
            await self._send_progress(
                event, f"🔎 搜索中… 已返回 {done}/{total} 个渠道", hint="搜索进度"
            )

        return on_progress

    def _progress_callback(
        self, event: AstrMessageEvent, enabled: bool, slot: int
    ) -> ProgressCallback:
        """下载进度：**始终**更新任务登记表，只在开启时才往聊天里发。

        聊天侧双阈值：百分比每进 25% 说一句；一分钟没有任何进展（慢节点上一张图能拖
        好几分钟）也照样报一次「仍在下载」，免得用户以为掉线——这就是心跳那一半。
        最短间隔（``PROGRESS_MIN_INTERVAL``）与发送超时由 `_send_progress` 统一把关：
        快下载一步就是 25%，没有这道约束的话 5 秒能刷出 4 条进度。
        """
        box: dict[str, float] = {"last_pct": -1.0, "heartbeat_at": time.monotonic()}

        async def on_progress(state: ProgressState) -> None:
            running = self._running.get(slot)
            if running is not None:
                running.state = state
            if not enabled:
                return

            now = time.monotonic()
            percent = state.percent
            if percent is None:
                # 总数未知时只有心跳：隔一阵报一次绝对计数
                if now - box["heartbeat_at"] < PROGRESS_STALL_INTERVAL:
                    return
                box["heartbeat_at"] = now
                text = f"📥 下载中，已完成 {state.counter}"
            else:
                # 有进展，或百分比之外的主计数（多章节本的章节数）在走：都算新信息。
                # 空转的零进度不算（渠道没给总数），免得每秒钟摇一次心跳
                stepped = percent - box["last_pct"] >= PROGRESS_STEP_PERCENT
                heartbeat = (
                    now - box["heartbeat_at"] >= PROGRESS_STALL_INTERVAL
                    and any((state.done, percent, state.bytes_downloaded))
                )
                if not stepped and not heartbeat:
                    return
                box["last_pct"] = percent
                if heartbeat:
                    box["heartbeat_at"] = now
                text = f"📥 下载中 {percent}%（{state.headline}）"
            await self._send_progress(event, text, hint="下载进度")

        return on_progress

    # ---- 任务登记：排队提示要说清「前面在跑什么、跑到哪」 ----

    def _begin_running(self, session_id: str, label: str) -> tuple[int, CancelToken]:
        self._task_seq += 1
        token = CancelToken()
        self._running[self._task_seq] = _RunningTask(
            label=label, session_id=session_id, cancel=token
        )
        return self._task_seq, token

    def _end_running(self, slot: int) -> None:
        self._running.pop(slot, None)

    def _remember_request(self, session_id: str, request: _LastRequest) -> None:
        """记下本会话的一条下载请求，队尾即「最近一本」。

        同一本再下一次只把它挪到队尾，不重复占位——否则 `/comic retry 全部` 会把同一本下好几遍。
        每个会话只留最近 `LAST_REQUEST_KEEP` 条、只留最近若干个会话，长时间运行也不会堆积。
        """
        records = [
            item
            for item in self._last_request.pop(session_id, [])
            if (item.command, item.comic_id) != (request.command, request.comic_id)
        ]
        records.append(request)
        del records[:-LAST_REQUEST_KEEP]
        self._last_request[session_id] = records
        while len(self._last_request) > LAST_REQUEST_LIMIT:
            self._last_request.pop(next(iter(self._last_request)))
        self._save_last_requests()

    # ---- 重试记录的落盘 ----

    def _last_request_file(self) -> Path:
        return self.data_dir / LAST_REQUEST_FILENAME

    def _load_last_requests(self) -> dict[str, list[_LastRequest]]:
        """读回上次存盘的下载记录；文件缺失、损坏或字段不对都只当没有记录。

        老版本每个会话只存一条（一个对象），读到这种形态就当成只有一条记录的队列。
        """
        path = self.data_dir / LAST_REQUEST_FILENAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning(f"[{PLUGIN_NAME}] 重试记录读取失败，按空处理: {exc}")
            return {}

        if not isinstance(raw, dict):
            logger.warning(f"[{PLUGIN_NAME}] 重试记录格式不对，按空处理")
            return {}

        loaded: dict[str, list[_LastRequest]] = {}
        for session_id, value in raw.items():
            if not isinstance(session_id, str):
                continue
            items = value if isinstance(value, list) else [value]
            records = [
                record
                for item in items
                if (record := _parse_last_request(item)) is not None
            ]
            if records:
                loaded[session_id] = records[-LAST_REQUEST_KEEP:]
        return loaded

    def _save_last_requests(self) -> None:
        """整表写回磁盘（原子替换）；落盘失败只记日志，不能影响这次下载。"""
        path = self._last_request_file()
        payload = {
            session_id: [
                {
                    "command": item.command,
                    "comic_id": item.comic_id,
                    "pack_format": item.pack_format,
                    "chapters": item.chapters,
                }
                for item in records
            ]
            for session_id, records in self._last_request.items()
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            tmp.replace(path)
        except OSError as exc:
            logger.warning(f"[{PLUGIN_NAME}] 重试记录写入失败（不影响下载）: {exc}")
            tmp.unlink(missing_ok=True)

    async def _handle_status(
        self, event: AstrMessageEvent, *, include_all: bool
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看当前在跑与排队的下载；管理员可以用 `全部` 看所有会话。只读，不动任何任务。"""
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        is_admin = bool(getattr(event, "is_admin", None) and event.is_admin())
        if include_all and not is_admin:
            yield event.plain_result(
                "❌ 只有管理员可以查看所有会话的下载；你自己的用 /comic status"
            )
            return

        indexes = self._queue_indexes()
        targets = [
            (slot, task)
            for slot, task in sorted(self._running.items())
            if include_all or task.session_id == session_id
        ]
        if not targets:
            others = sum(1 for task in self._running.values() if task.started)
            if others:
                # 「管理员可用…」只对管理员有意义：其他人照着这半句去发，只会收到拒绝
                tip = "（可用 /comic status 全部 看所有会话）" if is_admin else ""
                yield event.plain_result(
                    "ℹ️ 你这里没有在跑或排队的下载；"
                    f"另有 {others} 个其他会话的下载正在进行{tip}"
                )
            else:
                yield event.plain_result("ℹ️ 现在没有下载在跑，也没有排队的请求")
            return

        running = sum(1 for _, task in targets if task.started)
        queued = len(targets) - running
        head = "📊 全部下载状态" if include_all else "📊 当前下载状态"
        lines = [head]
        for slot, task in targets:
            line = self._task_line(task, queue_index=indexes.get(slot))
            if include_all:
                # 管理员看全体时要能分辨是谁的，带上会话末尾那段（群号/用户号）
                line = f"{line} · {_session_tag(task.session_id)}"
            lines.append(line)
        minutes = max(1, round(self.settings.download_timeout / 60))
        lines.append(
            f"⏱ 在跑 {running} / 排队 {queued} · 单本上限 {minutes} 分钟"
        )
        lines.append("⏹ 取消：/comic stop　↻ 接着下：/comic retry")
        yield event.plain_result("\n".join(lines))

    async def _handle_retry(
        self,
        event: AstrMessageEvent,
        pack_format: str | None = None,
        *,
        include_all: bool = False,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """重放本会话的下载记录，效果等同「再发一次同样的命令」。

        默认只重放最近一本；`include_all` 时按记录顺序把本会话记录过的每一本都重放一遍，
        打断了几本就接着下几本。存的是规范化后的 ID，所以重试不依赖搜索结果是否还在、
        也不需要用户回去翻原消息。
        """
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        records = list(self._last_request.get(session_id) or [])
        if not records:
            yield event.plain_result(
                "ℹ️ 本会话还没有下载记录，没有可重试的漫画；"
                "直接发 /comic <作品链接> 或 /<渠道命令> <ID> 开始一本新的"
            )
            return
        if not include_all:
            records = records[-1:]

        if not include_all:
            record = records[-1]
            channel = self._commands.get(record.command)
            if channel is None:
                yield event.plain_result(
                    f"❌ 上次用的渠道（{record.command}）现在没有启用，"
                    "重试前请先在插件配置里加回来"
                )
                return
            targets: list[tuple[BaseChannel, _LastRequest]] = [(channel, record)]
        else:
            targets = []
            missing: list[str] = []
            for record in records:
                channel = self._commands.get(record.command)
                if channel is None:
                    missing.append(record.command)
                    continue
                targets.append((channel, record))
            if missing:
                yield event.plain_result(
                    f"⚠️ 有几条记录的渠道现在没启用（"
                    f"{'、'.join(dict.fromkeys(missing))}），先跳过"
                )
            if not targets:
                yield event.plain_result(
                    "❌ 记录里用到的渠道现在都没启用，重试前请先在插件配置里加回来"
                )
                return
            if len(targets) > 1:
                listed = "、".join(
                    f"{channel.display_command} {record.comic_id}"
                    for channel, record in targets
                )
                yield event.plain_result(
                    f"↻ 按记录顺序接着下 {len(targets)} 本：{listed}"
                )

        for channel, record in targets:
            async for result in self._handle_download(
                event,
                channel.command,
                record.comic_id,
                allow_index=False,
                # 命令里临时指定的格式优先，其次沿用那次记录里的格式
                pack_format=pack_format or record.pack_format,
                # 章节范围也照原样重放：否则「接着下第 1-20 章」会变成悄悄下整本
                chapters=self._chapter_spec(record.chapters),
            ):
                yield result

    def _record_download_stat(
        self,
        channel: BaseChannel,
        result_state: str,
        outcome: DownloadOutcome | None,
    ) -> None:
        """把一次下载的结局记进运行期统计。

        失败与暂停也记：管理员真正要判断的是「这个渠道到底能不能用」，
        只数成功会把「十个请求全失败」显示成「零次下载」。
        """
        state_map = {
            "ok": OUTCOME_OK,
            "paused": OUTCOME_PAUSED,
            "fail": OUTCOME_FAIL,
        }
        size = 0
        if outcome is not None and outcome.pack.success:
            path = outcome.pack.output_path
            try:
                if path is not None and path.is_file():
                    size = path.stat().st_size
            except OSError:
                size = 0
        self.stats.record(
            channel.name,
            state_map.get(result_state, OUTCOME_FAIL),
            images=outcome.image_count if outcome is not None else 0,
            failed_images=outcome.failed_images if outcome is not None else 0,
            size_bytes=size,
            elapsed=outcome.elapsed if outcome is not None else 0.0,
        )

    # ==================== 维护：自检 / 统计 / 清理 ====================

    async def _handle_health(
        self, event: AstrMessageEvent, args: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic 测试 [渠道] [ID 或链接]`：先查本机环境，给了渠道再打一次站点。

        两段是分开的，因为它们是两个问题：
        - 不带参数只跑本地自检（依赖装没装、配置冲不冲突），毫秒级、不联网；
        - 带 ``<渠道> <ID>`` 才真打上游，与面板「状态 → 渠道测试」走同一个实现
          （`core/probe.py`），所以「面板通、命令不通」这种分叉不会出现。

        限管理员：输出里有依赖名与安装命令，普通群成员看了也做不了什么。
        """
        if not self._is_admin(event):
            yield event.plain_result(
                "❌ 只有管理员可以看环境自检：它报的是服务器依赖与站点连通性"
            )
            return

        channel_name, target = split_target_args(args)
        if not channel_name:
            # 不带参数 = 实际访问每个已启用渠道，看这台机器现在到底能用哪几个。
            # 本机依赖缺失也一并说：站点通了但缺组件，照样下不出来
            report = check_health(self.settings, self.channels)
            if not report.ok:
                yield event.plain_result(report.render())
            results = await selfcheck_channels(self.channels)
            yield event.plain_result(render_selfcheck(results))
            return

        report = check_health(self.settings, self.channels)
        if not target:
            # 只给了渠道名：说清还差什么，别让用户对着「没有这个渠道」猜
            yield event.plain_result(
                f"用法：/comic 测试 {channel_name} <作品 ID 或链接>\n"
                f"可用渠道：{known_channel_names(self.channels) or '（暂无）'}\n"
                f"只看本机环境：/comic 测试（不带参数）"
            )
            return

        # 本机有会让下载白费的问题时先说：站点通了也下不出文件，先修更要紧
        if not report.ok:
            yield event.plain_result(report.render())

        work_dir = self.temp_root / "probe" / f"{uuid.uuid4().hex}"
        try:
            outcome = await probe_channel(
                self.channels, channel_name, target, work_dir, with_cover=False
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        yield event.plain_result(outcome.render())

    async def _handle_stats(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic 统计`：下载计数（累计落盘 + 本次运行增量）。

        限管理员：累计数会一直留着，等于把「这台机器人被用了多少次」长期摆在那里；
        管理员需要它判断哪个渠道在用，普通群成员不需要。
        """
        if not self._is_admin(event):
            yield event.plain_result("❌ 只有管理员可以看下载统计")
            return
        yield event.plain_result(self.stats.render())

    async def _handle_clean(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """`/comic 清理`：把按现有配置已经过期的临时产物立刻删掉。

        只删「本来就该过期」的东西：过期断点、超 TTL 的封面临时图与榜单图、强杀残留的
        信息目录。正在下载的目录、未过期的断点、面板暂存与长期保存目录都不碰。
        限管理员：它会删文件。
        """
        if not self._is_admin(event):
            yield event.plain_result("❌ 只有管理员可以清理临时目录")
            return
        result = await asyncio.to_thread(
            cleanup_temp,
            self.temp_root,
            resume_ttl=float(self.settings.resume_ttl),
            active_dirs=self._active_work_dirs(),
        )
        yield event.plain_result(result.render())

    def _active_work_dirs(self) -> set[Path]:
        """正在被任务写入的目录：清理时要跳过它们。

        直接用任务层登记的 ``_ACTIVE_WORK_DIRS``（它按目录粒度记录，正在下的那本一定在里面）；
        只在任务层拿不到登记时退化成「整个断点根都不碰」——宁可少清，不能删掉别人正在写的目录。
        """
        active = active_work_dirs()
        if active:
            return active
        # 队列里还有没跑到的任务时也可能马上要用断点根，一并排掉
        if any(not item.started for item in self._running.values()):
            return {self.temp_root / RESUME_DIRNAME}
        return set()

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        """协议端拿不到身份时按「非管理员」处理：维护类命令宁可少给权限。"""
        checker = getattr(event, "is_admin", None)
        return bool(checker and checker())

    async def _handle_stop(
        self, event: AstrMessageEvent, *, include_all: bool
    ) -> AsyncGenerator[MessageEventResult, None]:
        """手动取消：默认只取消本会话自己的下载，管理员可以用 `全部` 一次收掉所有会话。

        取消与「到点暂停」等价——已经下好的图片留在断点里，重发同一条命令就能接着下。
        """
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        is_admin = bool(getattr(event, "is_admin", None) and event.is_admin())
        if include_all and not is_admin:
            yield event.plain_result("❌ 只有管理员可以取消所有会话的下载；你自己的用 /comic stop")
            return

        targets = [
            running
            for running in self._running.values()
            if include_all or running.session_id == session_id
        ]
        if not targets:
            others = len(self._running)
            if others:
                # 非管理员没有「全部」这一手，提它只会让人发出去再被拒一次
                tip = (
                    "（可用 /comic stop 全部 一起取消）"
                    if is_admin
                    else "（/comic stop 只管自己的）"
                )
                yield event.plain_result(
                    f"ℹ️ 你这里没有在跑的下载；另有 {others} 个其他会话的下载正在进行{tip}"
                )
            else:
                yield event.plain_result("ℹ️ 现在没有下载在跑")
            return

        lines = ["⏹ 已通知停止："]
        for running in targets:
            running.cancelled = True
            running.cancel.cancel()
            state = running.state
            if state is None:
                lines.append(f" · {running.label}：正在取漫画信息…")
            else:
                lines.append(
                    f" · {running.label}：{state.headline}"
                    f" · {format_size(state.bytes_downloaded)}"
                    f" · 已用 {state.elapsed:.0f}s"
                )
        lines.append("已下好的图片会保留，发 /comic retry 可以接着下")
        yield event.plain_result("\n".join(lines))

    def _task_line(self, task: _RunningTask, *, queue_index: int | None = None) -> str:
        """一条任务的状态行：在跑的给实时进度，排队的给位次。"""
        if not task.started:
            where = "排队中" if queue_index is None else f"排队中（第 {queue_index} 位）"
            return f" · {task.label}：{where}"
        state = task.state
        if state is None:
            return f" · {task.label}：正在取漫画信息…"
        return (
            f" · {task.label}：{state.headline}"
            f" · {format_size(state.bytes_downloaded)}"
            f" · 已用 {state.elapsed:.0f}s"
        )

    def _queue_indexes(self) -> dict[int, int]:
        """排队位次：按登记顺序（slot 递增）算，先登记者排在前面。"""
        queued = [
            slot for slot, task in sorted(self._running.items()) if not task.started
        ]
        return {slot: index for index, slot in enumerate(queued, 1)}

    def _queue_notice(self, session_id: str, slot: int) -> str:
        """排队提示：说清前面跑到哪、还要等这几个，用户才知道大概等多久。

        只列**本会话**的任务：别的会话在下什么属于别人的事，这里最多报个数。
        """
        lines = ["⏳ 前面的下载还没结束，你的请求已排队"]
        indexes = self._queue_indexes()
        others = 0
        for other_slot, task in sorted(self._running.items()):
            if other_slot == slot:
                continue
            if task.session_id != session_id:
                others += task.started
                continue
            lines.append(self._task_line(task, queue_index=indexes.get(other_slot)))
        if others:
            lines.append(f" · 另有 {others} 个其他会话的下载正在进行")
        minutes = max(1, round(self.settings.download_timeout / 60))
        lines.append(
            f"⏱ 单本上限 {minutes} 分钟，前面的结束后自动开始"
            "　📊 /comic status 看排队　⏹ /comic stop 取消"
        )
        return "\n".join(lines)

    @staticmethod
    def _tag_line(tags: list[str]) -> str:
        """标签行：只列前几条，超出上限标省略号。

        「简介」与下载完成摘要共用这一套写法：标签多的本站动辄几十个，
        全写出来会把消息挤过平台长度上限，反而看不到结论行。
        """
        shown = tags[:INFO_TAG_LIMIT]
        suffix = "…" if len(tags) > len(shown) else ""
        return f"标签：{'、'.join(shown)}{suffix}"

    def _format_outcome(self, outcome: DownloadOutcome) -> str:
        # 摘要里写明实际走的渠道：命令名只是入口，贴别的站点链接会把它带到对应站点
        channel = self.channels.get(outcome.meta.channel)
        label = channel.display_name if channel else outcome.meta.channel
        lines = [f"✅ {label} · {outcome.meta.display_title}"]
        if outcome.meta.author:
            lines.append(f"作者：{outcome.meta.author}")
        if outcome.meta.tags:
            lines.append(self._tag_line(outcome.meta.tags))
        if outcome.chapters_label:
            lines.append(f"章节：{outcome.chapters_label}")
        elif outcome.meta.chapter_count > 1:
            lines.append(f"章节：共 {outcome.meta.chapter_count} 章")
        count_line = f"图片：{outcome.image_count} 张"
        if outcome.failed_images:
            count_line += f"（{outcome.failed_images} 张失败）"
        lines.append(count_line)
        if outcome.pack.note:
            lines.append(f"⚠️ {outcome.pack.note}")

        # 与全局配置不一致说明这次是命令里指定的格式，否则用户会以为配置被改掉了
        if outcome.pack.fmt != self.settings.pack_format:
            lines.append(f"打包格式：{describe_pack_format(outcome.pack.fmt)}（本次指定）")

        if outcome.pack.fmt == "none":
            lines.append(f"已保存到本地：{outcome.source_dir}")
        elif outcome.pack.encrypted:
            lines.append("已加密打包")
        # 耗时统一并到最后一行：它和上面那句一样都是「这次结果如何」，不该为一个词再占一行
        lines[-1] = f"{lines[-1]}，耗时 {outcome.elapsed:.1f}s"
        return "\n".join(lines)

    def _resolve_data_dir(self) -> Path:
        try:
            path = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception as exc:  # 拿不到平台数据目录时退回插件目录，插件仍可用
            logger.error(f"[{PLUGIN_NAME}] 获取数据目录失败，回退到插件目录: {exc}")
            path = Path(__file__).parent / "data"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _resolve_save_dir(self) -> Path:
        """长期保存目录：只有 pack_format=none（仅本地保存）时会往这里写。"""
        raw = Path(self.settings.download_dir)
        path = raw if raw.is_absolute() else self.data_dir / raw
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _resolve_temp_dir(self) -> Path:
        """临时目录：下载图片与待发送的压缩包都放这里，发送完即删。"""
        path = self.data_dir / "temp"
        path.mkdir(parents=True, exist_ok=True)
        return path
