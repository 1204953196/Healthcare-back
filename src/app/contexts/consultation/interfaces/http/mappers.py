"""领域对象 → 传输模型。

接口层自己的翻译活儿。放在这里而不是领域对象上，是为了让领域模型不必知道
「前端需要哪些字段」——那会因为页面改动而反复变。

RAG 之后这里多了三块翻译：citations（正文 [n] 的映射）、retrieval（检索轨迹）、
grounding（接地校验）。它们都是「给人看的过程信息」，不是业务事实，
所以只在接口层出现，不进入领域规则。
"""

from __future__ import annotations

import re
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

# 历史回答末尾系统补过的「截断提示」。这些数字是「依据条数」的口径，
# 和正文里实际列了几条不是一回事（正文常只列 8 个，却写「另有 8 项未列出」）。
# 新回答已经不再生成这两句；旧记录仍在库里，对外展示时按展示层清理掉，
# 不改写数据库里的原文——回答正文属于不可变记录。
_LEGACY_TRUNCATION = re.compile(
    r"\s*（(?:共\s*\d+\s*项，另有\s*\d+\s*项未列出"
    r"|知识图谱共收录\s*\d+\s*项，正文只列出其中一部分，更多依据见「依据清单」。)）"
)


def strip_legacy_truncation(text: str) -> str:
    """去掉旧记录末尾的截断提示。没有就原样返回。"""
    if not text or "项" not in text:
        return text or ""
    return _LEGACY_TRUNCATION.sub("", text).strip()


def to_evidence_item(item) -> EvidenceItem:
    return EvidenceItem(
        kind=item.kind.value,
        title=item.title,
        summary=item.summary,
        source=item.source,
        page=item.page,
        score=item.score,
        verified=item.verified,
    )


def to_evidence_items(answer: Answer) -> list[EvidenceItem]:
    return [to_evidence_item(item) for item in answer.evidence.items]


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


def _evidence_total(answer: Answer) -> int:
    """对外的「依据总数」。

    图谱命中数是**翻页池**的大小；清单里还混着不参与翻页的条目（多步编排
    第二步的依据、文献摘录、召回补充）。总数按「用户最终能看到的条数」算，
    「另有 N 项」才对得上账——否则提示说少了 5 条，点开却是空的。
    """
    total = answer.evidence.known_total
    extra = len(answer.evidence.items) - answer.page_items
    return total + max(0, extra)


def to_ask_response(answer: Answer) -> AskResponse:
    total = _evidence_total(answer)
    return AskResponse(
        answer_id=answer.answer_id,
        question=answer.question,
        answer=strip_legacy_truncation(answer.content),
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        evidence_total=total,
        evidence_truncated=total > len(answer.evidence.items),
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
    total = _evidence_total(answer)
    return TurnItem(
        answer_id=answer.answer_id,
        turn_index=answer.turn_index,
        question=answer.question,
        answer=strip_legacy_truncation(answer.content),
        answer_status=answer.status.value,
        reliability=answer.reliability.value,
        notice=answer.notice,
        evidence=to_evidence_items(answer),
        evidence_total=total,
        evidence_truncated=total > len(answer.evidence.items),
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


def to_conversation_detail(
    detail: ConversationDetailData,
    *,
    truncation_verifier=None,
) -> ConversationDetail:
    """把会话详情翻成对外结构。

    truncation_verifier 用来在**展示前**确认「另有 N 项」这句话还成不成立：
    传进来的是 `ExpandAnswerEvidence.has_more`，返回 False 时把总数收回成
    已展示条数，前端就不会出现一个点开是空的入口。不传则完全保持旧行为。
    """
    base = to_conversation_summary(detail.conversation)
    turns: list[TurnItem] = []
    for turn in detail.turns:
        item = to_turn_item(turn)
        if truncation_verifier is not None and item.evidence_truncated:
            try:
                still_there = bool(truncation_verifier(turn))
            except Exception:
                still_there = False
            if not still_there:
                item = item.model_copy(
                    update={
                        "evidence_total": len(item.evidence),
                        "evidence_truncated": False,
                    }
                )
        turns.append(item)

    return ConversationDetail(**base.model_dump(), turns=turns)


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
