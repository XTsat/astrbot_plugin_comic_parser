"""AI 工具的会话侧支撑：待确认下载队列与确认令牌。

这一层**不依赖 AstrBot、也不调用任何模型**，只负责「已经校验过、等用户确认」的
下载请求的保存、过期与取用，方便在 `core/selftest.py` 里离线自测。真正的校验
（准入、黑名单、链接路由、章节解析）留在命令层，与聊天命令共用同一套。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field

from ..domain.constants import LLM_MAX_PENDING_PER_SESSION


@dataclass(slots=True)
class PreparedDownload:
    """一条已校验、等待确认的下载请求。"""

    token: str
    session_id: str
    channel_name: str
    display_name: str
    comic_id: str
    pack_format: str | None = None
    chapter_text: str | None = None
    created_at: float = field(default_factory=time.monotonic)

    def summary(self) -> str:
        """给用户/模型看的一行摘要：渠道 + ID，再补可选的章节与格式。"""
        parts = [f"{self.display_name} {self.comic_id}"]
        if self.chapter_text:
            parts.append(f"章节 {self.chapter_text}")
        if self.pack_format:
            parts.append(f"格式 {self.pack_format}")
        return "，".join(parts)


class PendingDownloads:
    """按会话保存待确认下载；令牌有有效期，每会话只留最近几条。"""

    def __init__(self, ttl_seconds: int = 180) -> None:
        self._ttl = max(0, int(ttl_seconds))
        self._items: dict[str, dict[str, PreparedDownload]] = {}

    @property
    def ttl(self) -> int:
        return self._ttl

    def _prune(self, now: float) -> None:
        if self._ttl <= 0:
            self._items.clear()
            return
        cutoff = now - self._ttl
        for session_id in list(self._items):
            bucket = self._items[session_id]
            for token, item in list(bucket.items()):
                if item.created_at < cutoff:
                    bucket.pop(token, None)
            if not bucket:
                self._items.pop(session_id, None)

    @staticmethod
    def _new_token(bucket: dict[str, PreparedDownload]) -> str:
        while True:
            token = secrets.token_hex(2).upper()
            if token not in bucket:
                return token

    def add(
        self,
        session_id: str,
        channel_name: str,
        display_name: str,
        comic_id: str,
        pack_format: str | None = None,
        chapter_text: str | None = None,
    ) -> PreparedDownload:
        """登记一条待确认请求；超过每会话上限时挤掉最早的一条。"""
        now = time.monotonic()
        self._prune(now)
        bucket = self._items.setdefault(session_id, {})
        token = self._new_token(bucket)
        item = PreparedDownload(
            token=token,
            session_id=session_id,
            channel_name=channel_name,
            display_name=display_name,
            comic_id=comic_id,
            pack_format=pack_format,
            chapter_text=chapter_text,
            created_at=now,
        )
        bucket[token] = item
        while len(bucket) > max(1, LLM_MAX_PENDING_PER_SESSION):
            oldest = min(bucket.values(), key=lambda entry: entry.created_at)
            bucket.pop(oldest.token, None)
        return item

    def take(self, session_id: str, token: str) -> PreparedDownload | None:
        """取出并作废一条待确认请求；令牌不存在或已过期时返回 None。"""
        self._prune(time.monotonic())
        bucket = self._items.get(session_id)
        if not bucket:
            return None
        item = bucket.pop((token or "").strip().upper(), None)
        if not bucket:
            self._items.pop(session_id, None)
        return item

    def clear(self, session_id: str) -> None:
        self._items.pop(session_id, None)

    def count(self, session_id: str) -> int:
        self._prune(time.monotonic())
        return len(self._items.get(session_id, {}))
