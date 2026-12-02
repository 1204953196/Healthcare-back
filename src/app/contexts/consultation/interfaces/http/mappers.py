"""领域对象 → 传输模型。

接口层自己的翻译活儿。放在这里而不是领域对象上，是为了让领域模型不必知道
「前端需要哪些字段」——那会因为页面改动而反复变。

RAG 之后这里多了三块翻译：citations（正文 [n] 的映射）、retrieval（检索轨迹）、
grounding（接地校验）。它们都是「给人看的过程信息」，不是业务事实，
所以只在接口层出现，不进入领域规则。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.application.conversations import ConversationDetail as ConversationDetailData
from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.model.conversation import Conversation
from app.contexts.consultation.interfaces.http.schemas import (
    AskResponse,
    CitationItem,
    ConversationDetail,
    ConversationSummary,
    EvidenceItem,
    GroundingInfo,
    RetrievalInfo,
    TurnItem,
)


def to_evidence_items(answer: Answer) -> list[EvidenceItem]:
    return [
        EvidenceItem(
            kind=item.kind.value,
            title=item.title,
            summary=item.summary,
            source=item.source,
            page=item.page,
            score=item.score,
            verified=item.verified,
        )
        for item in answer.evidence.items
    ]


def to_citation_items(answer: Answer) -> list[CitationItem]:
    return [
        CitationItem(
            index=citation.index,
            title=citation.title,
            source=citation.source,
            kind=citation.kind,
            page=citation.page,
            score=citation.score,
            chunk_id=citation.chunk_id,
            verified=citation.verified,
        )
        for citation in answer.citations
    ]


def to_retrieval_info(answer: Answer) -> RetrievalInfo:
    """把 dict 形式的轨迹收敛成强类型。未知字段直接忽略，方便以后加指标。"""
    trace = answer.rag_trace or {}
    known = set(RetrievalInfo.model_fields)
    return RetrievalInfo(**{key: value for key, value in trace.items() if key in known})


def to_grounding_info(answer: Answer) -> GroundingInfo | None:
    data = answer.grounding or {}
    if not data:
        return None
    known = set(GroundingInfo.model_fields)
    return GroundingInfo(**{key: value for key, value in data.items() if key in known})


def to_ask_response(answer: Answer) -> AskResponse:
    return AskResponse(
        answer_id=answer.answer_id,
        question=answer.question,
        answer=answer.content,
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        citations=to_citation_items(answer),
        retrieval=to_retrieval_info(answer),
        grounding=to_grounding_info(answer),
        answer_source="model" if answer.used_model else "template",
        needs_human_check=answer.needs_human_check,
        created_at=answer.created_at or datetime.now(),
    )


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
def to_turn_item(answer: Answer) -> TurnItem:
    return TurnItem(
        answer_id=answer.answer_id,
        turn_index=answer.turn_index,
        question=answer.question,
        answer=answer.content,
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        citations=to_citation_items(answer),
        retrieval=to_retrieval_info(answer),
        grounding=to_grounding_info(answer),
        answer_source="model" if answer.used_model else "template",
        needs_human_check=answer.needs_human_check,
        interrupted=answer.interrupted,
        created_at=answer.created_at or datetime.now(),
    )


def to_conversation_summary(conversation: Conversation) -> ConversationSummary:
    now = datetime.now()
    return ConversationSummary(
        conversation_id=conversation.conversation_id,
        title=conversation.title,
        operator=conversation.operator,
        turn_count=conversation.turn_count,
        last_question=conversation.last_question,
        created_at=conversation.created_at or now,
        updated_at=conversation.updated_at or now,
    )


def to_conversation_detail(detail: ConversationDetailData) -> ConversationDetail:
    base = to_conversation_summary(detail.conversation)
    return ConversationDetail(
        **base.model_dump(),
        turns=[to_turn_item(turn) for turn in detail.turns],
    )


def to_stream_evidence(evidence) -> list[EvidenceItem]:
    """流式 meta 事件里的依据列表。

    这里不按「会话轮次」翻译，而是直接翻一个个 Evidence——meta 事件发生时
    本轮记录还没生成，只有上下文里的依据可用。
    """
    return [
        EvidenceItem(
            kind=item.kind.value,
            title=item.title,
            summary=item.summary,
            source=item.source,
            page=item.page,
            score=item.score,
            verified=item.verified,
        )
        for item in evidence
    ]
