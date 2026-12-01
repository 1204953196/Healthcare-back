"""领域模型测试。

这一层是全系统最值得写测试的地方：规则都在这，而且不需要任何外部服务。
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus, Reliability, ReviewStatus
from app.contexts.consultation.domain.model.question import MAX_LENGTH, Question
from app.shared.errors import InvalidQuestionError, ReviewConflictError


# --------------------------------------------------------------------- 问题
def test_question_trims_whitespace():
    assert Question(text="  高血压有什么症状？\u3000").text == "高血压有什么症状？"


def test_question_rejects_blank():
    with pytest.raises(InvalidQuestionError):
        Question(text="   ")


def test_question_rejects_overlong_text():
    with pytest.raises(InvalidQuestionError):
        Question(text="高" * (MAX_LENGTH + 1))


# --------------------------------------------------------------------- 回答
def _answer() -> Answer:
    return Answer(
        answer_id="a-1",
        question="高血压有什么症状？",
        content="常见症状包括头晕、头痛。",
        status=AnswerStatus.ANSWERED,
        reliability=Reliability.SUPPORTED,
    )


def test_approve_sets_review_fields():
    answer = _answer()
    answer.approve(reviewer="张医生", final_reply="建议先监测血压。")

    assert answer.review_status is ReviewStatus.APPROVED
    assert answer.final_reply == "建议先监测血压。"
    assert answer.reviewer == "张医生"
    assert answer.reviewed_at is not None


def test_approve_without_reply_falls_back_to_system_answer():
    answer = _answer()
    answer.approve(reviewer="张医生", final_reply="  ")

    assert answer.final_reply == answer.content


def test_cannot_review_twice():
    answer = _answer()
    answer.approve(reviewer="张医生", final_reply="已确认")

    with pytest.raises(ReviewConflictError):
        answer.reject(reviewer="李医生", reason="不对")


def test_needs_human_check_for_insufficient_answer():
    answer = _answer()
    assert answer.needs_human_check is False

    answer.reliability = Reliability.INSUFFICIENT
    assert answer.needs_human_check is True
