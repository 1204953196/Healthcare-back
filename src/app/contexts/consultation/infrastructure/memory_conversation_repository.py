"""内存会话仓储。

没开持久化时用它顶上：会话能建、能聊、能删除，重启就没了。
单测里也直接用它，不依赖 MySQL。

max_items 用于「持久化开启时的降级镜像」：只兜底最近活跃的会话，
避免长时间运行的服务因镜像无限增长。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.conversation import Conversation


class InMemoryConversationRepository:
    def __init__(self, max_items: int | None = None) -> None:
        self._items: dict[str, Conversation] = {}
        self._max_items = max_items if max_items and max_items > 0 else None

    def save(self, conversation: Conversation) -> None:
        self._items[conversation.conversation_id] = conversation
        if self._max_items is not None and len(self._items) > self._max_items:
            overflow = len(self._items) - self._max_items
            oldest = sorted(
                self._items.values(), key=lambda item: item.updated_at or datetime.min
            )[:overflow]
            for item in oldest:
                self._items.pop(item.conversation_id, None)

    def get(self, conversation_id: str) -> Conversation | None:
        return self._items.get(conversation_id)

    def _filtered(self, operator: str = "", keyword: str = "") -> list[Conversation]:
        items = [item for item in self._items.values() if item.turn_count > 0]
        if operator:
            items = [item for item in items if item.operator == operator]
        needle = (keyword or "").strip().lower()
        if needle:
            items = [
                item
                for item in items
                if needle in (item.title or "").lower()
                or needle in (item.last_question or "").lower()
            ]
        # 没有更新时间的排到最后，不让它顶掉正常会话
        items.sort(key=lambda item: item.updated_at or datetime.min, reverse=True)
        return items

    def list_recent(
        self,
        limit: int = 30,
        operator: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[Conversation]:
        items = self._filtered(operator, keyword)
        start = max(0, offset)
        return items[start:start + limit]

    def count_recent(self, operator: str = "", keyword: str = "") -> int:
        return len(self._filtered(operator, keyword))

    def delete(self, conversation_id: str) -> None:
        self._items.pop(conversation_id, None)
