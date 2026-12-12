"""文件名处理：上游标题可能带路径分隔符、控制字符或超长，落盘前必须清洗。"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..domain.constants import (
    DEFAULT_FILENAME_MAX_LENGTH,
    DEFAULT_FILENAME_TEMPLATE,
    FILENAME_MAX_BYTES,
    FILENAME_TEMPLATES,
)

_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")
# 未设密码时模板里的密码段要整段消失，不能留下孤零零的 "()" 或 "#PW"
_PASSWORD_SEGMENT = re.compile(r"\(\{password\}\)|#PW\{password\}")

# 预留 ".zip" / 分段序号 "(密码)" 等后缀的空间
DEFAULT_NAME_LIMIT = 80


class _SafeDict(dict[str, str]):
    """模板里写了不认识的占位符时留空，而不是抛 KeyError。"""

    def __missing__(self, key: str) -> str:
        return ""


def _clean(text: str) -> str:
    """只做非法字符与空白归一，不截断、不兜底，便于分段拼装时控制总长度。"""
    return _WHITESPACE.sub(" ", _ILLEGAL_CHARS.sub("_", text))


def _fit_bytes(text: str, budget: int) -> str:
    """切出 UTF-8 字节数不超过 budget 的前缀；按字节切完再解码，丢掉被切一半的字符。

    字符数放得下、字节数放不下时落盘会直接 ENAMETOOLONG（中文 1 字符 3 字节，100 字就是
    300 字节，超过单名 255 字节的上限），所以字节这一道不能省。
    """
    if budget <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    return raw[:budget].decode("utf-8", errors="ignore")


def _truncate(text: str, limit: int) -> str:
    """按字符数截断，再按 UTF-8 字节收一道。"""
    return _fit_bytes(text[:limit], FILENAME_MAX_BYTES)


def sanitize_filename(name: str, limit: int = DEFAULT_NAME_LIMIT) -> str:
    """清洗成可安全落盘的文件名（不含扩展名）。"""
    # 两端残留的 "_" 是被替换掉的非法字符留下的痕迹，一并去掉
    cleaned = _clean(name).strip(" ._")
    if not cleaned:
        return "comic"
    return _truncate(cleaned, limit).strip(" ._") or "comic"


def resolve_template(template: str, custom_template: str = "") -> str:
    """把配置里的模板选项翻译成模板字符串；未知选项回落默认模板。"""
    if template == "custom":
        return custom_template.strip() or FILENAME_TEMPLATES[DEFAULT_FILENAME_TEMPLATE]
    return FILENAME_TEMPLATES.get(template) or FILENAME_TEMPLATES[
        DEFAULT_FILENAME_TEMPLATE
    ]


def parse_replace_rules(items: Sequence[tuple[str, str]]) -> dict[str, str]:
    """把 ``(原词, 替换词)`` 条目收敛成「原词 → 替换词」字典。

    同一个原词写了多条时以最后一条为准（后写的覆盖先写的），替换词可以是空串，
    表示把命中的词删掉。
    """
    return {source: target for source, target in items if source}


def build_replace_rules(
    enabled: bool, entries: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """把配置里的替换条目整理成可用的规则，长的原词先替换。

    总开关关闭时返回空规则：词表本身留在配置里，随时能再打开，不必逐条删除。
    返回按原词长度降序排列：先替换长词，避免长词被更短的规则抢先命中、也避免短词把
    长词拆坏。
    """
    if not enabled:
        return []
    rules = parse_replace_rules(entries)
    return sorted(rules.items(), key=lambda item: len(item[0]), reverse=True)


def apply_replacements(text: str, rules: Sequence[tuple[str, str]]) -> str:
    """按给定顺序对文本做字面替换（规则已按原词长度降序）。"""
    for source, target in rules:
        if source in text:
            text = text.replace(source, target)
    return text


def build_package_name(
    title: str,
    comic_id: str,
    template: str = DEFAULT_FILENAME_TEMPLATE,
    custom_template: str = "",
    password: str = "",
    author: str = "",
    short_id: str = "",
    name_limit: int = DEFAULT_FILENAME_MAX_LENGTH,
    replace_rules: Sequence[tuple[str, str]] = (),
) -> str:
    """按模板生成本次打包的基名（不含扩展名）。

    密码是否出现在文件名里由模板决定：模板带 `{password}` 才写，没设密码时该段整体去掉。
    `short_id` 是渠道给的 ID 简写，留空时退回完整 ID，模板里写 `{id_short}` 才会用到。
    `name_limit` 是用户配置的长度上限（字符数），超长时只截标题，不截密码段。
    `replace_rules` 是「原词→替换词」列表，只作用于标题与作者，不碰 ID 与密码。
    """
    if replace_rules:
        title = apply_replacements(title, replace_rules)
        author = apply_replacements(author, replace_rules)
    pattern = resolve_template(template, custom_template)
    if not password:
        pattern = _PASSWORD_SEGMENT.sub("", pattern)
    values = _SafeDict(
        title=title,
        id=comic_id,
        id_short=short_id or comic_id,
        author=author,
        password=password,
    )
    segment = _PASSWORD_SEGMENT.search(pattern) if password else None
    if segment is None:
        return sanitize_filename(pattern.format_map(values), limit=name_limit)
    # 密码段写在末尾、标题又长到超过上限时，整串截断会把密码截掉或截半，
    # 用户照着残缺密码打不开文件——先给密码段留位，再拿剩下的长度截标题。
    password_text = _clean(segment.group(0).replace("{password}", password))
    head = _clean(pattern[: segment.start()].format_map(values))
    tail = _clean(pattern[segment.end() :].format_map(values))
    room = max(name_limit - len(password_text), 0)
    if len(head) + len(tail) > room:
        head = head[:room]
        tail = tail[: max(room - len(head), 0)]
    # 字符数够了、字节数不一定够：按 UTF-8 字节再收一道，同样只收标题，密码段保持完整
    budget = max(FILENAME_MAX_BYTES - len(password_text.encode("utf-8")), 0)
    head = _fit_bytes(head, budget)
    tail = _fit_bytes(tail, budget - len(head.encode("utf-8")))
    return (head + password_text + tail).strip(" ._") or "comic"


def build_fallback_name(
    comic_id: str,
    short_id: str = "",
    password: str = "",
    template: str = DEFAULT_FILENAME_TEMPLATE,
    custom_template: str = "",
) -> str:
    """上传被平台按文件名拦截时改用的中性基名：只留 `[ID]`，密码段按模板保留，去掉标题。

    QQ 群文件会对文件名做内容审查，标题里带敏感词会让整次上传被拒（-134）。这里给出
    一个不含标题、只带 ID（模板用到密码段时再加 `(密码)`）的名字用于重试；模板本身是
    「仅标题」这类没有 ID 占位符的，同样退成只含 ID 的中性名。
    """
    pattern = resolve_template(template, custom_template)
    ident = (short_id or comic_id).strip()
    if not ident:
        return ""
    suffix = f"({_clean(password)})" if password and "{password}" in pattern else ""
    # 上限放小：ID 本身够短，中性名不需要沿用标题那套长名字的空间
    return sanitize_filename(f"[{ident}]{suffix}", limit=60)
