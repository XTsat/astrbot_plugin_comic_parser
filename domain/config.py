"""配置解析。

WebUI 的配置是裸 dict（含用户手改的脏值），这里统一收口成强类型对象：
类型转换失败一律回落到默认值，绝不让配置问题在业务层炸成运行时异常。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .chapters import ChapterSpec
from .constants import (
    COVER_CENSOR_STYLES,
    DEFAULT_CHAPTER_LIST_LIMIT,
    DEFAULT_CHAPTER_RANGE,
    DEFAULT_ESTIMATE_IMAGE_KB,
    DEFAULT_ESTIMATE_SAMPLE_COUNT,
    DEFAULT_ESTIMATE_SAMPLE_ENABLED,
    DEFAULT_CLEAN_TEMP_ON_START,
    DEFAULT_COVER_CAPTION,
    DEFAULT_COVER_CENSOR,
    DEFAULT_COVER_CENSOR_BLOCK,
    DEFAULT_COVER_CENSOR_PADDING,
    DEFAULT_COVER_CENSOR_STYLE,
    DEFAULT_COVER_FULL_CENSOR_AREA,
    DEFAULT_COVER_RECALL_SECONDS,
    DEFAULT_COVER_RETRY_STRONG,
    DEFAULT_COVER_SEND,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DEFAULT_FILENAME_MAX_LENGTH,
    DEFAULT_FILENAME_REPLACE_SCOPES,
    DEFAULT_FILENAME_TEMPLATE,
    DEFAULT_GROUP_FILE_FOLDER,
    DEFAULT_LLM_CONFIRM_TTL,
    DEFAULT_LLM_DOWNLOAD,
    DEFAULT_LLM_ENABLED,
    DEFAULT_LLM_MAX_RESULTS,
    DEFAULT_LLM_RANKING,
    DEFAULT_LLM_REQUIRE_CONFIRM,
    DEFAULT_LLM_SEARCH,
    DEFAULT_LLM_SKIP_WHEN_OBVIOUS,
    DEFAULT_ID_BLACKLIST_ACTIONS,
    DEFAULT_ID_BLACKLIST_MESSAGE,
    ID_BLACKLIST_ACTIONS,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_NSFW_AUTO_DOWNLOAD,
    DEFAULT_NSFW_IMGSZ,
    DEFAULT_IMAGE_SEARCH_BASE_URL,
    DEFAULT_IMAGE_SEARCH_ENABLED,
    DEFAULT_IMAGE_SEARCH_MAX_RESULTS,
    DEFAULT_IMAGE_SEARCH_MIN_SIMILARITY,
    DEFAULT_IMAGE_SEARCH_PREFER_CHINESE,
    DEFAULT_IMAGE_SEARCH_PROXY,
    DEFAULT_IMAGE_SEARCH_STRICT,
    DEFAULT_IMAGE_SEARCH_TITLE_LIMIT,
    DEFAULT_IMAGE_SEARCH_USE_PROXY,
    DEFAULT_IMAGE_SEARCH_TIMEOUT,
    DEFAULT_NSFW_MODEL_PRESET,
    DEFAULT_NSFW_THRESHOLD,
    DEFAULT_PACK_FORMAT,
    DEFAULT_PROBE_CACHE_TTL,
    DEFAULT_PROBE_ENABLED,
    DEFAULT_PROBE_MIN_SPEED,
    DEFAULT_PROBE_TIMEOUT,
    DEFAULT_PROGRESS_STYLE,
    DEFAULT_RESUME_TTL,
    DEFAULT_RANKING_AGGREGATE_LIMIT,
    DEFAULT_RANKING_BOARD,
    DEFAULT_RANKING_CACHE_TTL,
    DEFAULT_RANKING_COOLDOWN,
    DEFAULT_RANKING_ENABLED,
    DEFAULT_RANKING_IMAGE_COLUMNS,
    DEFAULT_RANKING_IMAGE_PAGE_SIZE,
    DEFAULT_RANKING_IMAGE_SHOW_AUTHOR,
    DEFAULT_RANKING_IMAGE_SHOW_ID,
    DEFAULT_RANKING_MAX_CHAPTERS,
    DEFAULT_RANKING_MAX_PAGES,
    DEFAULT_RANKING_OUTPUT,
    DEFAULT_RANKING_PAGE_SIZE,
    DEFAULT_RANKING_TIMEOUT,
    DEFAULT_RETRY_TIMES,
    DEFAULT_SEARCH_AGGREGATE_LIMIT,
    DEFAULT_SEARCH_AUTO_PROXY,
    DEFAULT_SEARCH_AUTO_PROXY_TIMEOUT,
    DEFAULT_SEARCH_CACHE_TTL,
    DEFAULT_SEARCH_COOLDOWN,
    DEFAULT_SEARCH_ENABLED,
    DEFAULT_SEARCH_PAGE_SIZE,
    DEFAULT_SEARCH_REPLY_INDEX,
    DEFAULT_SEARCH_TIMEOUT,
    DEFAULT_SEGMENT_TIMEOUT,
    FILENAME_LENGTH_RANGE,
    FILENAME_REPLACE_SCOPES,
    LLM_CONFIRM_TTL_RANGE,
    LLM_MAX_RESULTS_LIMIT,
    FILENAME_TEMPLATES,
    NSFW_IMGSZ_RANGE,
    NSFW_MODEL_PRESETS,
    PACK_FORMATS,
    PROGRESS_STYLES,
    RANKING_BOARDS,
    RANKING_IMAGE_COLUMNS_RANGE,
    RANKING_IMAGE_PAGE_SIZES,
    RANKING_MAX_CHAPTERS_LIMIT,
    RANKING_MAX_PAGES_LIMIT,
    RANKING_OUTPUTS,
)
from .errors import ChapterError

# template_list 里每条渠道配置都带这个 key，标记它属于哪个渠道模板
TEMPLATE_KEY = "__template_key"

# 渠道内部名改过之后的老键：存量配置里仍是旧名，读的时候映射到现名，避免用户重配一遍
LEGACY_CHANNEL_KEYS = {"pica": "picacg"}


def _as_int(raw: Any, default: int, minimum: int | None = None) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def _as_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def _as_float(
    raw: Any, default: float, minimum: float | None = None, maximum: float | None = None
) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if minimum is not None and value < minimum:
        return minimum
    if maximum is not None and value > maximum:
        return maximum
    return value


def _as_str(raw: Any, default: str = "") -> str:
    return raw.strip() if isinstance(raw, str) else default


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name)
    return value if isinstance(value, Mapping) else {}


def _as_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def _as_replace_pairs(raw: Any) -> list[tuple[str, str]]:
    """把「标题映射规则」的一行一条 ``原词=替换词`` 收敛成 ``(原词, 替换词)``。

    没有等号的行、原词为空的行都跳过（新加还没填的条目就是空的）；替换词可以为空，
    表示把命中的词删掉。同一个原词出现多次时由调用方按「后写的为准」处理。
    """
    if not isinstance(raw, list):
        return []
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        source, separator, target = item.partition("=")
        if not separator:
            continue
        source = source.strip()
        if source:
            pairs.append((source, target.strip()))
    return pairs


def _as_choice_list(
    raw: Any, allowed: tuple[str, ...], default: tuple[str, ...]
) -> list[str]:
    """多选框的值：只留认识的项，顺序按常量走。

    用户把选项全取消（存成空列表）是合法的「暂时不启用任何范围」，不能回落成默认值；
    只有类型写错（存成字符串、null）才回落到默认值。
    """
    if not isinstance(raw, list):
        return list(default)
    picked = {item.strip().lower() for item in raw if isinstance(item, str)}
    return [choice for choice in allowed if choice in picked]


@dataclass(slots=True)
class PluginSettings:
    """全局设置。渠道私有配置留在 channels 里，由各渠道自行解释。"""

    whitelist: list[str] = field(default_factory=list)
    blacklist: list[str] = field(default_factory=list)
    # 作品 ID 黑名单：与会话白/黑名单分开，管的是「哪一本」而不是「谁在用」
    id_blacklist: list[str] = field(default_factory=list)
    id_blacklist_actions: list[str] = field(
        default_factory=lambda: list(DEFAULT_ID_BLACKLIST_ACTIONS)
    )
    # 命中黑名单时回的那句话：整句可替换，留空回落默认文案
    id_blacklist_message: str = DEFAULT_ID_BLACKLIST_MESSAGE
    debounce_interval: int = 60
    download_dir: str = "downloads"
    pack_format: str = DEFAULT_PACK_FORMAT
    pack_password: str = ""
    filename_template: str = DEFAULT_FILENAME_TEMPLATE
    filename_custom: str = ""
    filename_max_length: int = DEFAULT_FILENAME_MAX_LENGTH
    # 标题映射：总开关、作用范围与规则（初始词表来自 schema 默认值）
    filename_sanitize: bool = True
    filename_replace_scopes: list[str] = field(
        default_factory=lambda: list(DEFAULT_FILENAME_REPLACE_SCOPES)
    )
    filename_replace: list[tuple[str, str]] = field(default_factory=list)
    auto_delete_after_send: bool = True
    upload_to_group_file: bool = True
    group_file_folder: str = DEFAULT_GROUP_FILE_FOLDER
    group_file_create_folder: bool = True
    progress_style: str = DEFAULT_PROGRESS_STYLE
    show_result_summary: bool = True
    clean_temp_on_start: bool = DEFAULT_CLEAN_TEMP_ON_START
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS
    download_timeout: int = DEFAULT_DOWNLOAD_TIMEOUT
    download_retry_times: int = DEFAULT_RETRY_TIMES
    segment_timeout: int = DEFAULT_SEGMENT_TIMEOUT
    resume_ttl: int = DEFAULT_RESUME_TTL
    # 章节：不写范围时默认下哪几章（空 = 整本），以及列章节目录时最多显示多少条
    chapter_default_range: str = DEFAULT_CHAPTER_RANGE
    chapter_list_limit: int = DEFAULT_CHAPTER_LIST_LIMIT
    # 下载前体积估算：没拿到真实体积时按「页数 × 单张体积」估；抽样开启时真下几张再算
    estimate_image_kb: int = DEFAULT_ESTIMATE_IMAGE_KB
    estimate_sample_enabled: bool = DEFAULT_ESTIMATE_SAMPLE_ENABLED
    estimate_sample_count: int = DEFAULT_ESTIMATE_SAMPLE_COUNT
    # 下载前测速（探测）：独立成一组，四项都可调
    probe_enabled: bool = DEFAULT_PROBE_ENABLED
    probe_timeout: int = DEFAULT_PROBE_TIMEOUT
    probe_min_speed: int = DEFAULT_PROBE_MIN_SPEED
    probe_cache_ttl: int = DEFAULT_PROBE_CACHE_TTL
    # 搜索：独立成一组；超时是聚合搜索不被单个慢渠道拖住的关键
    image_search_enabled: bool = DEFAULT_IMAGE_SEARCH_ENABLED
    image_search_base_url: str = DEFAULT_IMAGE_SEARCH_BASE_URL
    image_search_timeout: int = DEFAULT_IMAGE_SEARCH_TIMEOUT
    image_search_max_results: int = DEFAULT_IMAGE_SEARCH_MAX_RESULTS
    image_search_min_similarity: float = DEFAULT_IMAGE_SEARCH_MIN_SIMILARITY
    image_search_prefer_chinese: bool = DEFAULT_IMAGE_SEARCH_PREFER_CHINESE
    image_search_title_limit: int = DEFAULT_IMAGE_SEARCH_TITLE_LIMIT
    image_search_strict: bool = DEFAULT_IMAGE_SEARCH_STRICT
    image_search_use_proxy: bool = DEFAULT_IMAGE_SEARCH_USE_PROXY
    image_search_proxy: str = DEFAULT_IMAGE_SEARCH_PROXY
    search_enabled: bool = DEFAULT_SEARCH_ENABLED
    search_timeout: int = DEFAULT_SEARCH_TIMEOUT
    search_page_size: int = DEFAULT_SEARCH_PAGE_SIZE
    search_aggregate_limit: int = DEFAULT_SEARCH_AGGREGATE_LIMIT
    search_cache_ttl: int = DEFAULT_SEARCH_CACHE_TTL
    search_cooldown: int = DEFAULT_SEARCH_COOLDOWN
    search_reply_index: bool = DEFAULT_SEARCH_REPLY_INDEX
    search_auto_proxy: bool = DEFAULT_SEARCH_AUTO_PROXY
    search_auto_proxy_timeout: int = DEFAULT_SEARCH_AUTO_PROXY_TIMEOUT
    # AI 工具（LLM function-calling）：默认关闭，避免模型在用户没要求时下载
    llm_enabled: bool = DEFAULT_LLM_ENABLED
    llm_download: bool = DEFAULT_LLM_DOWNLOAD
    llm_search: bool = DEFAULT_LLM_SEARCH
    llm_ranking: bool = DEFAULT_LLM_RANKING
    llm_require_confirm: bool = DEFAULT_LLM_REQUIRE_CONFIRM
    llm_skip_confirm_when_obvious: bool = DEFAULT_LLM_SKIP_WHEN_OBVIOUS
    llm_confirm_ttl: int = DEFAULT_LLM_CONFIRM_TTL
    llm_max_results: int = DEFAULT_LLM_MAX_RESULTS
    # 排行榜：独立成一组；窗口是跨渠道统一词汇，各渠道只能实现自己有的那几档
    ranking_enabled: bool = DEFAULT_RANKING_ENABLED
    ranking_default_board: str = DEFAULT_RANKING_BOARD
    ranking_timeout: int = DEFAULT_RANKING_TIMEOUT
    ranking_page_size: int = DEFAULT_RANKING_PAGE_SIZE
    ranking_aggregate_limit: int = DEFAULT_RANKING_AGGREGATE_LIMIT
    ranking_max_pages: int = DEFAULT_RANKING_MAX_PAGES
    ranking_max_chapters: int = DEFAULT_RANKING_MAX_CHAPTERS
    ranking_cache_ttl: int = DEFAULT_RANKING_CACHE_TTL
    ranking_cooldown: int = DEFAULT_RANKING_COOLDOWN
    ranking_output: str = DEFAULT_RANKING_OUTPUT
    ranking_image_page_size: int = DEFAULT_RANKING_IMAGE_PAGE_SIZE
    ranking_image_columns: int = DEFAULT_RANKING_IMAGE_COLUMNS
    ranking_image_show_author: bool = DEFAULT_RANKING_IMAGE_SHOW_AUTHOR
    ranking_image_show_id: bool = DEFAULT_RANKING_IMAGE_SHOW_ID
    # 封面：下载完成后单独发一张图，打码复用 NSFW 检测框；
    # 封面说明跟随「发送下载完成摘要」，不另设开关
    cover_send: bool = DEFAULT_COVER_SEND
    cover_caption: bool = DEFAULT_COVER_CAPTION
    cover_recall_seconds: int = DEFAULT_COVER_RECALL_SECONDS
    cover_censor: bool = DEFAULT_COVER_CENSOR
    cover_censor_style: str = DEFAULT_COVER_CENSOR_STYLE
    cover_censor_padding: int = DEFAULT_COVER_CENSOR_PADDING
    cover_censor_block: int = DEFAULT_COVER_CENSOR_BLOCK
    cover_full_censor_area: float = DEFAULT_COVER_FULL_CENSOR_AREA
    cover_retry_strong: bool = DEFAULT_COVER_RETRY_STRONG
    # NSFW 模型与评分：权重默认不随插件分发，由开关按需下载
    nsfw_threshold: float = DEFAULT_NSFW_THRESHOLD
    nsfw_imgsz: int = DEFAULT_NSFW_IMGSZ
    nsfw_model_preset: str = DEFAULT_NSFW_MODEL_PRESET
    nsfw_auto_download: bool = DEFAULT_NSFW_AUTO_DOWNLOAD
    nsfw_model_url: str = ""
    proxy: str = ""
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)

    def ranking_size_ok(self, page_count: int, chapter_count: int) -> bool:
        """榜单准入：页数与章节数都没超上限才进榜（0 表示不限，取不到按通过算）。

        判定放在这里而不是各渠道里：渠道负责把页数/章节数查回来，谁该进榜由这一处说了算，
        榜单服务与补数据的渠道才不会各判一套。
        """
        max_pages = max(0, int(self.ranking_max_pages))
        if max_pages and page_count > max_pages:
            return False
        max_chapters = max(0, int(self.ranking_max_chapters))
        return not (max_chapters and chapter_count > max_chapters)

    @property
    def ranking_cap_label(self) -> str:
        """上限的说明文案（如「300 页或 10 章」），两个都关掉时为空串。"""
        pages = max(0, int(self.ranking_max_pages))
        chapters = max(0, int(self.ranking_max_chapters))
        if pages and chapters:
            return f"{pages} 页或 {chapters} 章"
        if pages:
            return f"{pages} 页"
        return f"{chapters} 章" if chapters else ""

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> PluginSettings:
        data: Mapping[str, Any] = config or {}
        packing = _section(data, "packing")
        download = _section(data, "download")
        access = _section(data, "access")
        probe = _section(data, "probe")
        search = _section(data, "search")
        llm = _section(data, "llm")
        image_search = _section(data, "image_search")
        ranking = _section(data, "ranking")
        ranking_image = ranking.get("image")
        ranking_image = ranking_image if isinstance(ranking_image, Mapping) else {}
        cover = _section(data, "cover")
        # 打码与模型各嵌在「封面与模型」的一个子块里，与封面共用一张卡片；
        # 旧配置里 censor 是个 bool（打码还没分组），非 Mapping 一律按默认值兜底
        censor = cover.get("censor")
        censor = censor if isinstance(censor, Mapping) else {}
        model = cover.get("model")
        model = model if isinstance(model, Mapping) else {}

        pack_format = _as_str(
            packing.get("pack_format"), DEFAULT_PACK_FORMAT
        )
        if pack_format not in PACK_FORMATS:
            pack_format = DEFAULT_PACK_FORMAT
        progress_style = _as_str(
            download.get("progress_style"), DEFAULT_PROGRESS_STYLE
        )
        if progress_style not in PROGRESS_STYLES:
            progress_style = DEFAULT_PROGRESS_STYLE
        ranking_board = _as_str(
            ranking.get("default_board"), DEFAULT_RANKING_BOARD
        )
        if ranking_board not in RANKING_BOARDS:
            ranking_board = DEFAULT_RANKING_BOARD
        ranking_output = _as_str(ranking.get("output"), DEFAULT_RANKING_OUTPUT)
        if ranking_output not in RANKING_OUTPUTS:
            ranking_output = DEFAULT_RANKING_OUTPUT
        # 一页几张只能取 3/6/9：排版按整行排，任意数字会排出半行残格
        ranking_image_size = _as_int(
            ranking_image.get("page_size"), DEFAULT_RANKING_IMAGE_PAGE_SIZE, minimum=1
        )
        if ranking_image_size not in RANKING_IMAGE_PAGE_SIZES:
            ranking_image_size = min(
                RANKING_IMAGE_PAGE_SIZES,
                key=lambda value: abs(value - ranking_image_size),
            )
        ranking_image_columns = _as_int(
            ranking_image.get("columns"), DEFAULT_RANKING_IMAGE_COLUMNS, minimum=1
        )
        ranking_image_columns = min(
            max(ranking_image_columns, RANKING_IMAGE_COLUMNS_RANGE[0]),
            RANKING_IMAGE_COLUMNS_RANGE[1],
        )
        censor_style = _as_str(
            censor.get("style"), DEFAULT_COVER_CENSOR_STYLE
        )
        if censor_style not in COVER_CENSOR_STYLES:
            censor_style = DEFAULT_COVER_CENSOR_STYLE
        model_preset = _as_str(
            model.get("preset"), DEFAULT_NSFW_MODEL_PRESET
        ).lower()
        if model_preset not in NSFW_MODEL_PRESETS:
            model_preset = DEFAULT_NSFW_MODEL_PRESET

        # 章节默认范围：配错了按「整本」走，不让一处笔误把所有下载卡死；
        # 写到无法解析时用户还能靠命令里的「章节 1-20」临时指定
        chapter_default_range = _as_str(
            download.get("chapter_default_range"), DEFAULT_CHAPTER_RANGE
        )
        if chapter_default_range:
            try:
                ChapterSpec.parse(chapter_default_range)
            except ChapterError:
                chapter_default_range = DEFAULT_CHAPTER_RANGE

        filename_template = _as_str(
            packing.get("filename_template"), DEFAULT_FILENAME_TEMPLATE
        )
        if filename_template not in FILENAME_TEMPLATES:
            filename_template = DEFAULT_FILENAME_TEMPLATE
        filename_max_length = _as_int(
            packing.get("filename_max_length"), DEFAULT_FILENAME_MAX_LENGTH
        )
        if not (
            FILENAME_LENGTH_RANGE[0] <= filename_max_length <= FILENAME_LENGTH_RANGE[1]
        ):
            filename_max_length = DEFAULT_FILENAME_MAX_LENGTH
        filename_sanitize = _as_bool(packing.get("filename_sanitize"), True)
        filename_replace = _as_replace_pairs(packing.get("filename_replace"))

        return cls(
            whitelist=_as_str_list(access.get("whitelist")),
            blacklist=_as_str_list(access.get("blacklist")),
            id_blacklist=_as_str_list(access.get("id_blacklist")),
            id_blacklist_actions=_as_choice_list(
                access.get("id_blacklist_actions"),
                ID_BLACKLIST_ACTIONS,
                DEFAULT_ID_BLACKLIST_ACTIONS,
            ),
            id_blacklist_message=(
                _as_str(
                    access.get("id_blacklist_message"), DEFAULT_ID_BLACKLIST_MESSAGE
                )
                or DEFAULT_ID_BLACKLIST_MESSAGE
            ),
            debounce_interval=_as_int(
                access.get("debounce_interval"), 60, minimum=0
            ),
            download_dir=_as_str(
                packing.get("download_dir"), "downloads"
            )
            or "downloads",
            pack_format=pack_format,
            pack_password=_as_str(packing.get("pack_password")),
            filename_template=filename_template,
            filename_custom=_as_str(packing.get("filename_custom")),
            filename_max_length=filename_max_length,
            filename_sanitize=filename_sanitize,
            filename_replace_scopes=_as_choice_list(
                packing.get("filename_replace_scopes"),
                FILENAME_REPLACE_SCOPES,
                DEFAULT_FILENAME_REPLACE_SCOPES,
            ),
            filename_replace=filename_replace,
            auto_delete_after_send=_as_bool(
                packing.get("auto_delete_after_send"), True
            ),
            upload_to_group_file=_as_bool(
                packing.get("upload_to_group_file"), True
            ),
            group_file_folder=_as_str(
                packing.get("group_file_folder"), DEFAULT_GROUP_FILE_FOLDER
            ),
            group_file_create_folder=_as_bool(
                packing.get("group_file_create_folder"), True
            ),
            progress_style=progress_style,
            show_result_summary=_as_bool(
                download.get("show_result_summary"), True
            ),
            clean_temp_on_start=_as_bool(
                packing.get("clean_temp_on_start"), DEFAULT_CLEAN_TEMP_ON_START
            ),
            max_concurrent_tasks=_as_int(
                download.get("max_concurrent_tasks"),
                DEFAULT_MAX_CONCURRENT_TASKS,
                minimum=1,
            ),
            download_timeout=_as_int(
                download.get("timeout"),
                DEFAULT_DOWNLOAD_TIMEOUT,
                minimum=60,
            ),
            download_retry_times=_as_int(
                download.get("retry_times"),
                DEFAULT_RETRY_TIMES,
                minimum=0,
            ),
            segment_timeout=_as_int(
                download.get("segment_timeout"), DEFAULT_SEGMENT_TIMEOUT, minimum=0
            ),
            resume_ttl=_as_int(
                download.get("resume_ttl"), DEFAULT_RESUME_TTL, minimum=0
            ),
            chapter_default_range=chapter_default_range,
            chapter_list_limit=_as_int(
                download.get("chapter_list_limit"),
                DEFAULT_CHAPTER_LIST_LIMIT,
                minimum=0,
            ),
            # 单张体积给下限 10 KB、上限 20 MB：配成 0 会让估算恒为 0，配成天文数字会算出荒唐值
            estimate_image_kb=min(
                _as_int(
                    download.get("estimate_image_kb"),
                    DEFAULT_ESTIMATE_IMAGE_KB,
                    minimum=10,
                ),
                20 * 1024,
            ),
            estimate_sample_enabled=_as_bool(
                download.get("estimate_sample_enabled"),
                DEFAULT_ESTIMATE_SAMPLE_ENABLED,
            ),
            estimate_sample_count=min(
                _as_int(
                    download.get("estimate_sample_count"),
                    DEFAULT_ESTIMATE_SAMPLE_COUNT,
                    minimum=1,
                ),
                10,
            ),
            # 「下载前测速」搬进 probe 分组；老配置的 download.domain_race 继续认，
            # 否则升级后用户原本关掉的测速会悄悄变回开启
            probe_enabled=_as_bool(
                probe.get("enable"),
                _as_bool(download.get("domain_race"), DEFAULT_PROBE_ENABLED),
            ),
            probe_timeout=_as_int(
                probe.get("timeout"), DEFAULT_PROBE_TIMEOUT, minimum=1
            ),
            probe_min_speed=_as_int(
                probe.get("min_speed"), DEFAULT_PROBE_MIN_SPEED, minimum=0
            ),
            probe_cache_ttl=_as_int(
                probe.get("cache_ttl"), DEFAULT_PROBE_CACHE_TTL, minimum=0
            ),
            image_search_enabled=_as_bool(
                image_search.get("enable"), DEFAULT_IMAGE_SEARCH_ENABLED
            ),
            image_search_base_url=(
                str(image_search.get("base_url") or "").strip()
                or DEFAULT_IMAGE_SEARCH_BASE_URL
            ),
            image_search_timeout=min(
                _as_int(
                    image_search.get("timeout"),
                    DEFAULT_IMAGE_SEARCH_TIMEOUT,
                    minimum=1,
                ),
                300,
            ),
            image_search_max_results=min(
                _as_int(
                    image_search.get("max_results"),
                    DEFAULT_IMAGE_SEARCH_MAX_RESULTS,
                    minimum=1,
                ),
                20,
            ),
            image_search_min_similarity=_as_float(
                image_search.get("min_similarity"),
                DEFAULT_IMAGE_SEARCH_MIN_SIMILARITY,
                minimum=0.0,
                maximum=100.0,
            ),
            image_search_prefer_chinese=_as_bool(
                image_search.get("prefer_chinese"), DEFAULT_IMAGE_SEARCH_PREFER_CHINESE
            ),
            image_search_strict=_as_bool(
                image_search.get("strict_default"), DEFAULT_IMAGE_SEARCH_STRICT
            ),
            # 0 表示不截断；上限 200 是为了不让一条标题把整页结果挤成三行
            image_search_title_limit=min(
                _as_int(
                    image_search.get("title_limit"),
                    DEFAULT_IMAGE_SEARCH_TITLE_LIMIT,
                    minimum=0,
                ),
                200,
            ),
            image_search_use_proxy=_as_bool(
                image_search.get("use_proxy"), DEFAULT_IMAGE_SEARCH_USE_PROXY
            ),
            image_search_proxy=_as_str(
                image_search.get("proxy"), DEFAULT_IMAGE_SEARCH_PROXY
            ),
            search_enabled=_as_bool(search.get("enable"), DEFAULT_SEARCH_ENABLED),
            # 超时给下限 1 秒、上限 120 秒：配成 0 会让每次搜索立刻判超时
            search_timeout=min(
                _as_int(search.get("timeout"), DEFAULT_SEARCH_TIMEOUT, minimum=1), 120
            ),
            search_page_size=min(
                _as_int(search.get("page_size"), DEFAULT_SEARCH_PAGE_SIZE, minimum=1),
                20,
            ),
            search_aggregate_limit=min(
                _as_int(
                    search.get("aggregate_limit"),
                    DEFAULT_SEARCH_AGGREGATE_LIMIT,
                    minimum=1,
                ),
                30,
            ),
            search_cache_ttl=_as_int(
                search.get("cache_ttl"), DEFAULT_SEARCH_CACHE_TTL, minimum=0
            ),
            search_cooldown=_as_int(
                search.get("cooldown"), DEFAULT_SEARCH_COOLDOWN, minimum=0
            ),
            # 引用结果消息回序号即可下载：只影响「只回一个数字」这条路，
            # 带 /comic 前缀的命令下载不受影响
            search_reply_index=_as_bool(
                search.get("reply_index"), DEFAULT_SEARCH_REPLY_INDEX
            ),
            search_auto_proxy=_as_bool(
                search.get("auto_proxy"), DEFAULT_SEARCH_AUTO_PROXY
            ),
            # 自动代理重试是额外预算，给 1–120 秒；配成 0 会让重试立刻判超时
            search_auto_proxy_timeout=min(
                _as_int(
                    search.get("auto_proxy_timeout"),
                    DEFAULT_SEARCH_AUTO_PROXY_TIMEOUT,
                    minimum=1,
                ),
                120,
            ),
            llm_enabled=_as_bool(llm.get("enable"), DEFAULT_LLM_ENABLED),
            llm_download=_as_bool(llm.get("download"), DEFAULT_LLM_DOWNLOAD),
            llm_search=_as_bool(llm.get("search"), DEFAULT_LLM_SEARCH),
            llm_ranking=_as_bool(llm.get("ranking"), DEFAULT_LLM_RANKING),
            llm_require_confirm=_as_bool(
                llm.get("require_confirm"), DEFAULT_LLM_REQUIRE_CONFIRM
            ),
            llm_skip_confirm_when_obvious=_as_bool(
                llm.get("skip_confirm_when_obvious"),
                DEFAULT_LLM_SKIP_WHEN_OBVIOUS,
            ),
            llm_confirm_ttl=min(
                max(
                    _as_int(
                        llm.get("confirm_ttl"),
                        DEFAULT_LLM_CONFIRM_TTL,
                        minimum=LLM_CONFIRM_TTL_RANGE[0],
                    ),
                    LLM_CONFIRM_TTL_RANGE[0],
                ),
                LLM_CONFIRM_TTL_RANGE[1],
            ),
            llm_max_results=min(
                _as_int(
                    llm.get("max_results"),
                    DEFAULT_LLM_MAX_RESULTS,
                    minimum=1,
                ),
                LLM_MAX_RESULTS_LIMIT,
            ),
            ranking_enabled=_as_bool(
                ranking.get("enable"), DEFAULT_RANKING_ENABLED
            ),
            ranking_default_board=ranking_board,
            ranking_timeout=min(
                _as_int(ranking.get("timeout"), DEFAULT_RANKING_TIMEOUT, minimum=1),
                120,
            ),
            ranking_page_size=min(
                _as_int(ranking.get("page_size"), DEFAULT_RANKING_PAGE_SIZE, minimum=1),
                30,
            ),
            ranking_aggregate_limit=min(
                _as_int(
                    ranking.get("aggregate_limit"),
                    DEFAULT_RANKING_AGGREGATE_LIMIT,
                    minimum=1,
                ),
                20,
            ),
            ranking_max_pages=min(
                _as_int(
                    ranking.get("max_pages"), DEFAULT_RANKING_MAX_PAGES, minimum=0
                ),
                RANKING_MAX_PAGES_LIMIT,
            ),
            ranking_max_chapters=min(
                _as_int(
                    ranking.get("max_chapters"),
                    DEFAULT_RANKING_MAX_CHAPTERS,
                    minimum=0,
                ),
                RANKING_MAX_CHAPTERS_LIMIT,
            ),
            ranking_cache_ttl=_as_int(
                ranking.get("cache_ttl"), DEFAULT_RANKING_CACHE_TTL, minimum=0
            ),
            ranking_cooldown=_as_int(
                ranking.get("cooldown"), DEFAULT_RANKING_COOLDOWN, minimum=0
            ),
            ranking_output=ranking_output,
            ranking_image_page_size=ranking_image_size,
            ranking_image_columns=ranking_image_columns,
            ranking_image_show_author=_as_bool(
                ranking_image.get("show_author"), DEFAULT_RANKING_IMAGE_SHOW_AUTHOR
            ),
            ranking_image_show_id=_as_bool(
                ranking_image.get("show_id"), DEFAULT_RANKING_IMAGE_SHOW_ID
            ),
            cover_send=_as_bool(cover.get("send"), DEFAULT_COVER_SEND),
            cover_caption=_as_bool(cover.get("caption"), DEFAULT_COVER_CAPTION),
            cover_recall_seconds=_as_int(
                cover.get("recall_seconds"), DEFAULT_COVER_RECALL_SECONDS, minimum=0
            ),
            cover_censor=_as_bool(censor.get("enable"), DEFAULT_COVER_CENSOR),
            cover_censor_style=censor_style,
            cover_censor_padding=_as_int(
                censor.get("padding"), DEFAULT_COVER_CENSOR_PADDING, minimum=0
            ),
            cover_censor_block=_as_int(
                censor.get("block"), DEFAULT_COVER_CENSOR_BLOCK, minimum=2
            ),
            cover_full_censor_area=_as_float(
                censor.get("full_area"),
                DEFAULT_COVER_FULL_CENSOR_AREA,
                minimum=0.0,
                maximum=1.0,
            ),
            cover_retry_strong=_as_bool(
                censor.get("retry_strong"), DEFAULT_COVER_RETRY_STRONG
            ),
            nsfw_threshold=_as_float(
                model.get("threshold"), DEFAULT_NSFW_THRESHOLD, minimum=0.01, maximum=0.99
            ),
            nsfw_imgsz=min(
                max(
                    _as_int(model.get("imgsz"), DEFAULT_NSFW_IMGSZ),
                    NSFW_IMGSZ_RANGE[0],
                ),
                NSFW_IMGSZ_RANGE[1],
            ),
            nsfw_model_preset=model_preset,
            nsfw_auto_download=_as_bool(
                model.get("auto_download"), DEFAULT_NSFW_AUTO_DOWNLOAD
            ),
            nsfw_model_url=_as_str(model.get("download_url")),
            proxy=_as_str(download.get("proxy")),
            channels=_parse_channels(data.get("channels")),
        )

    def channel_options(self, channel_name: str) -> dict[str, Any] | None:
        """取出某渠道的模板配置；返回 None 表示用户没有添加该渠道。"""
        return self.channels.get(channel_name)

    @property
    def enabled_channel_names(self) -> list[str]:
        return [
            name
            for name, options in self.channels.items()
            if _as_bool(options.get("enable"), True)
        ]


def _parse_channels(raw: Any) -> dict[str, dict[str, Any]]:
    """把 template_list 的条目收敛成 {渠道名: 条目}。

    同一渠道被添加多次时后者覆盖前者——WebUI 里靠前的条目通常是用户已经废弃的旧配置。
    """
    channels: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, list):
        return channels
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = _as_str(item.get(TEMPLATE_KEY))
        if not name:
            continue
        channels[LEGACY_CHANNEL_KEYS.get(name, name)] = item
    return channels
