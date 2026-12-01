"""回答仓储端口。

只做持久化，不含业务规则。用例层拿到的是完整的 Answer 聚合。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.answer import Answer, ReviewStatus


class AnswerRepository(Protocol):
    def save(self, answer: Answer) -> None:
        """新增或覆盖一条记录（按 answer_id）。"""
        ...

    def get(self, answer_id: str) -> Answer | None:
        """按主键取一条，取不到返回 None。"""
        ...

    def list_recent(self, limit: int = 20, review_status: ReviewStatus | None = None) -> list[Answer]:
        """按创建时间倒序取最近的记录，可选按审核状态过滤。"""
        ...

    def update_review(self, answer: Answer) -> None:
        """只更新审核相关字段，避免整行覆盖。"""
        ...
