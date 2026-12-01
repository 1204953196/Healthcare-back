"""用例：查看问答历史。

咨询人员要能翻自己刚问过什么、哪些还没审。当前版本不做账号体系，
所以不按人过滤，只按审核状态和时间倒序。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.answer import Answer, ReviewStatus
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository

# 一次最多返回多少条，防止前端一屏拉几千条
MAX_LIMIT = 100
DEFAULT_LIMIT = 20


class ListAnswers:
    def __init__(self, repository: AnswerRepository) -> None:
        self._repository = repository

    def execute(self, limit: int = DEFAULT_LIMIT, review_status: ReviewStatus | None = None) -> list[Answer]:
        safe_limit = max(1, min(limit, MAX_LIMIT))
        return self._repository.list_recent(limit=safe_limit, review_status=review_status)
