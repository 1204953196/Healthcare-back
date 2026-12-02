"""回答仓储端口。

只做持久化，不含业务规则。用例层拿到的是完整的 Answer 聚合。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.answer import Answer


class AnswerRepository(Protocol):
    def save(self, answer: Answer) -> None:
        """新增或覆盖一条记录（按 answer_id）。"""
        ...

    def get(self, answer_id: str) -> Answer | None:
        """按主键取一条，取不到返回 None。"""
        ...

    def list_recent(self, limit: int = 20) -> list[Answer]:
        """按创建时间倒序取最近的记录。"""
        ...

    def list_by_conversation(self, conversation_id: str) -> list[Answer]:
        """取一段会话的全部轮次，按 turn_index 正序。

        多轮问答要按发生顺序拼上下文，顺序错了上下文就是错的，
        所以排序责任放在仓储里，不用调用方自己 sort。
        """
        ...

    def delete_by_conversation(self, conversation_id: str) -> int:
        """删除一段会话的全部轮次，返回删除条数。"""
        ...
