"""内存仓储。

没开持久化时用它顶上——问答照样能跑，只是重启后记录没了。
测试里也直接用它，不依赖 MySQL。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.answer import Answer, ReviewStatus


class InMemoryAnswerRepository:
    def __init__(self) -> None:
        self._items: dict[str, Answer] = {}

    def save(self, answer: Answer) -> None:
        self._items[answer.answer_id] = answer

    def get(self, answer_id: str) -> Answer | None:
        return self._items.get(answer_id)

    def list_recent(self, limit: int = 20, review_status: ReviewStatus | None = None) -> list[Answer]:
        items = list(self._items.values())
        if review_status is not None:
            items = [item for item in items if item.review_status is review_status]

        # 没有创建时间的排到最后，不让它顶掉正常记录
        items.sort(key=lambda item: item.created_at or datetime.min, reverse=True)
        return items[:limit]

    def update_review(self, answer: Answer) -> None:
        self._items[answer.answer_id] = answer
