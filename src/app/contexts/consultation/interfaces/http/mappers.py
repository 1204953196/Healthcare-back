"""领域对象 → 传输模型。

接口层自己的翻译活儿。放在这里而不是领域对象上，是为了让领域模型不必知道
「前端需要哪些字段」——那会因为页面改动而反复变。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.interfaces.http.schemas import AnswerRecord, AskResponse, EvidenceItem


def to_evidence_items(answer: Answer) -> list[EvidenceItem]:
    return [
        EvidenceItem(kind=item.kind.value, title=item.title, summary=item.summary, source=item.source)
        for item in answer.evidence.items
    ]


def to_ask_response(answer: Answer) -> AskResponse:
    return AskResponse(
        answer_id=answer.answer_id,
        question=answer.question,
        answer=answer.content,
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        needs_human_check=answer.needs_human_check,
        review_status=answer.review_status.value,
        created_at=answer.created_at or datetime.now(),
    )


def to_answer_record(answer: Answer) -> AnswerRecord:
    return AnswerRecord(
        answer_id=answer.answer_id,
        question=answer.question,
        answer=answer.content,
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        needs_human_check=answer.needs_human_check,
        operator=answer.operator,
        review_status=answer.review_status.value,
        final_reply=answer.final_reply,
        reviewer=answer.reviewer,
        reviewed_at=answer.reviewed_at,
        created_at=answer.created_at or datetime.now(),
    )
