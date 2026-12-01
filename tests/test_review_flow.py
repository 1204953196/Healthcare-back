"""审核闭环测试：通过、驳回、重复审核、记录不存在。

全部走内存仓储，不依赖 MySQL。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.contexts.consultation.application.get_answer import GetAnswer
from app.contexts.consultation.application.list_answers import ListAnswers
from app.contexts.consultation.application.review_answer import ReviewAction, ReviewAnswer
from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus, Reliability, ReviewStatus
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.shared.errors import AnswerNotFoundError, ReviewConflictError


def _seed(repository: InMemoryAnswerRepository, answer_id: str = "a-1") -> Answer:
    answer = Answer(
        answer_id=answer_id,
        question="感冒有什么症状",
        content="「感冒」可能出现的症状包括：头痛、鼻塞。",
        status=AnswerStatus.ANSWERED,
        reliability=Reliability.SUPPORTED,
        evidence=EvidenceBundle(items=[Evidence(kind=EvidenceKind.GRAPH, title="头痛", source="测试")]),
        operator="张三",
        created_at=datetime(2026, 12, 1, 20, 0, 0),
    )
    repository.save(answer)
    return answer


def test_approve_sets_final_reply():
    repository = InMemoryAnswerRepository()
    _seed(repository)

    answer = ReviewAnswer(repository).execute(
        "a-1", action=ReviewAction.APPROVE, reviewer="李医生", content="建议多休息，若发热请及时就医。"
    )

    assert answer.review_status is ReviewStatus.APPROVED
    assert answer.final_reply == "建议多休息，若发热请及时就医。"
    assert answer.reviewer == "李医生"
    # 存回去的那份也应该是更新后的
    assert repository.get("a-1").review_status is ReviewStatus.APPROVED


def test_approve_without_content_keeps_system_answer():
    repository = InMemoryAnswerRepository()
    seed = _seed(repository)

    answer = ReviewAnswer(repository).execute("a-1", action=ReviewAction.APPROVE, reviewer="李医生", content="")

    assert answer.final_reply == seed.content


def test_reject_requires_reason_as_final_reply():
    repository = InMemoryAnswerRepository()
    _seed(repository)

    answer = ReviewAnswer(repository).execute(
        "a-1", action=ReviewAction.REJECT, reviewer="李医生", content="依据不足，重新咨询"
    )

    assert answer.review_status is ReviewStatus.REJECTED
    assert answer.final_reply == "依据不足，重新咨询"


def test_cannot_review_same_answer_twice():
    repository = InMemoryAnswerRepository()
    _seed(repository)
    use_case = ReviewAnswer(repository)
    use_case.execute("a-1", action=ReviewAction.APPROVE, reviewer="李医生", content="已确认")

    with pytest.raises(ReviewConflictError):
        use_case.execute("a-1", action=ReviewAction.REJECT, reviewer="王医生", content="反悔了")


def test_review_missing_answer_raises_not_found():
    with pytest.raises(AnswerNotFoundError):
        ReviewAnswer(InMemoryAnswerRepository()).execute("不存在", action=ReviewAction.APPROVE, reviewer="李医生")


def test_list_filters_by_review_status():
    repository = InMemoryAnswerRepository()
    _seed(repository, "a-1")
    _seed(repository, "a-2")
    ReviewAnswer(repository).execute("a-1", action=ReviewAction.APPROVE, reviewer="李医生", content="ok")

    pending = ListAnswers(repository).execute(review_status=ReviewStatus.PENDING)
    approved = ListAnswers(repository).execute(review_status=ReviewStatus.APPROVED)

    assert [item.answer_id for item in pending] == ["a-2"]
    assert [item.answer_id for item in approved] == ["a-1"]


def test_get_returns_full_evidence():
    repository = InMemoryAnswerRepository()
    _seed(repository)

    answer = GetAnswer(repository).execute("a-1")

    assert answer.evidence.items[0].title == "头痛"


def test_get_missing_answer_raises_not_found():
    with pytest.raises(AnswerNotFoundError):
        GetAnswer(InMemoryAnswerRepository()).execute("不存在")


def test_limit_is_clamped():
    repository = InMemoryAnswerRepository()
    for index in range(5):
        _seed(repository, f"a-{index}")

    assert len(ListAnswers(repository).execute(limit=2)) == 2
    assert len(ListAnswers(repository).execute(limit=999)) == 5
