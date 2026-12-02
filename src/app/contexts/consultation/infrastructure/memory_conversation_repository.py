"""内存会话仓储。

没开持久化时用它顶上：会话能建、能聊、能删除，重启就没了。
单测里也直接用它，不依赖 MySQL。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.conversation import Conversation


class InMemoryConversationRepository:
    def __init__(self) -> None:
        self._items: dict[str, Conversation] = {}

    def save(self, conversation: Conversation) -> None:
        self._items[conversation.conversation_id] = conversation

    def get(self, conversation_id: str) -> Conversation | None:
        return self._items.get(conversation_id)

    def list_recent(
        self,
        limit: int = 30,
        operator: str = "",
    ) -> list[Conversation]:
        items = [item for item in self._items.values() if item.turn_count > 0]
        if operator:
            items = [item for item in items if item.operator == operator]

        # 没有更新时间的排到最后，不让它顶掉正常会话
        items.sort(key=lambda item: item.updated_at or datetime.min, reverse=True)
        return items[:limit]

    def delete(self, conversation_id: str) -> None:
        self._items.pop(conversation_id, None)
