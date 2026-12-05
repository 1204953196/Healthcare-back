"""内存仓储。

没开持久化时用它顶上——问答照样能跑，只是重启后记录没了。
测试里也直接用它，不依赖 MySQL。

max_items 用于「持久化开启时的降级镜像」：内存里的副本只是兜底，不能让
长时间运行的服务因镜像而无限增长；超出后按创建时间淘汰最旧的记录。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.answer import Answer


class InMemoryAnswerRepository:
    def __init__(self, max_items: int | None = None) -> None:
        self._items: dict[str, Answer] = {}
        self._max_items = max_items if max_items and max_items > 0 else None

    def save(self, answer: Answer) -> None:
        self._items[answer.answer_id] = answer
        if self._max_items is not None and len(self._items) > self._max_items:
            overflow = len(self._items) - self._max_items
            oldest = sorted(
                self._items.values(), key=lambda item: item.created_at or datetime.min
            )[:overflow]
            for item in oldest:
                self._items.pop(item.answer_id, None)

    def get(self, answer_id: str) -> Answer | None:
        return self._items.get(answer_id)

    def list_recent(self, limit: int = 20) -> list[Answer]:
        items = list(self._items.values())

        # 没有创建时间的排到最后，不让它顶掉正常记录
        items.sort(key=lambda item: item.created_at or datetime.min, reverse=True)
        return items[:limit]

    def list_by_conversation(self, conversation_id: str) -> list[Answer]:
        items = [item for item in self._items.values() if item.conversation_id == conversation_id]
        # turn_index 为 0 的是改造前的历史记录，按创建时间兜底排序，别和正常轮次抢位置
        items.sort(key=lambda item: (item.turn_index or 0, item.created_at or datetime.min))
        return items

    def delete_by_conversation(self, conversation_id: str) -> int:
        targets = [
            answer_id
            for answer_id, item in self._items.items()
            if item.conversation_id == conversation_id
        ]
        for answer_id in targets:
            self._items.pop(answer_id, None)
        return len(targets)
