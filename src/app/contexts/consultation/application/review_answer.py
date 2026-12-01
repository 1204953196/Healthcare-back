"""用例：审核回答。

咨询人员看完成系统的参考回答后，二选一：
    通过 → 定稿对外回复（可以改写成自己的话）
    驳回 → 写明原因，这条回答不采纳

规则本身不在这里——「只能审一次」「通过必须留回复」都写在 Answer 实体里。
这一层只负责：取出来 → 调实体 → 存回去。
"""

from __future__ import annotations

import logging
from enum import Enum

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.shared.errors import AnswerNotFoundError, AppError

logger = logging.getLogger(__name__)


class ReviewAction(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class InvalidReviewActionError(AppError):
    code = "invalid_review_action"
    http_status = 400
    user_message = "审核动作只能是 approve 或 reject。"


class ReviewAnswer:
    def __init__(self, repository: AnswerRepository) -> None:
        self._repository = repository

    def execute(self, answer_id: str, *, action: ReviewAction, reviewer: str, content: str = "") -> Answer:
        answer = self._repository.get(answer_id)
        if answer is None:
            raise AnswerNotFoundError()

        if action is ReviewAction.APPROVE:
            answer.approve(reviewer=reviewer, final_reply=content)
        elif action is ReviewAction.REJECT:
            answer.reject(reviewer=reviewer, reason=content)
        else:
            raise InvalidReviewActionError()

        self._repository.update_review(answer)
        logger.info("回答 %s 已被 %s %s", answer_id, reviewer, action.value)
        return answer
