"""通用工具层：不感知业务语义，可被任何上层复用。"""

from .filename import (
    build_fallback_name,
    build_package_name,
    build_replace_rules,
    resolve_template,
    sanitize_filename,
)
from .files import find_existing_image, write_image_atomically
from .font import cjk_available, load_font
from .format import format_size, truncate_keep_tail
from .link import host_matches, split_link
from .pack_format import (
    describe_pack_format,
    split_chapter_directive,
    split_pack_format,
)
from .title import AI_MARK_BADGE, has_ai_mark

__all__ = [
    "AI_MARK_BADGE",
    "build_fallback_name",
    "build_package_name",
    "build_replace_rules",
    "cjk_available",
    "describe_pack_format",
    "find_existing_image",
    "format_size",
    "has_ai_mark",
    "host_matches",
    "load_font",
    "resolve_template",
    "sanitize_filename",
    "split_chapter_directive",
    "split_link",
    "split_pack_format",
    "truncate_keep_tail",
    "write_image_atomically",
]
