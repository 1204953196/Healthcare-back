"""用例：查看单条问答详情。

审核前咨询人员要能翻依据——所以要能按 id 取回完整记录。
取不到就明确报「没有这条记录」，而不是返回空对象让前端猜。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.shared.errors import AnswerNotFoundError


class GetAnswer:
    def __init__(self, repository: AnswerRepository) -> None:
        self._repository = repository

    def execute(self, answer_id: str) -> Answer:
        answer = self._repository.get(answer_id)
        if answer is None:
            raise AnswerNotFoundError()
        return answer
