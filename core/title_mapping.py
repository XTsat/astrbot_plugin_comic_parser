"""各渠道输出共用的标题映射：统一总开关、范围与词表。"""

from __future__ import annotations

from ..domain.config import PluginSettings
from ..utils.filename import apply_replacements, build_replace_rules


def replacement_rules_for(
    settings: PluginSettings, scope: str
) -> list[tuple[str, str]]:
    """按总开关和生效范围取同一份标题映射规则。"""
    return build_replace_rules(
        settings.filename_sanitize and scope in settings.filename_replace_scopes,
        settings.filename_replace,
    )


def map_title(text: str, settings: PluginSettings, scope: str) -> str:
    """仅映射本次展示文本，不修改渠道返回的标题或作者。"""
    return apply_replacements(text, replacement_rules_for(settings, scope))
