"""路由：问答（FR-001 ~ FR-003）。

接口层只做三件事：收参数、调用例、把领域对象翻译成响应。
翻译逻辑放在 mappers.py。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.contexts.consultation.interfaces.http.mappers import (
    to_ask_response,
    to_evidence_item,
)
from app.contexts.consultation.interfaces.http.schemas import (
    AnswerEvidencePage,
    AskRequest,
    AskResponse,
)
from app.contexts.consultation.interfaces.http.security import require_consult_access

router = APIRouter(prefix="/qa", tags=["问答"], dependencies=[Depends(require_consult_access)])


@router.post(
    "/ask",
    response_model=AskResponse,
    summary="提交咨询问题",
    description="接收自然语言问题，返回带依据参考的回答。依据不足或服务降级时会明确提示。",
)
def ask(payload: AskRequest, request: Request) -> AskResponse:
    container = request.app.state.container
    answer = container.ask_question.execute(payload.question, operator=payload.operator)
    return to_ask_response(answer)


@router.get(
    "/answers/{answer_id}/evidence",
    response_model=AnswerEvidencePage,
    summary="查看更多依据",
    description=(
        "当回答里的依据被截断（evidence_truncated=true）时，按 offset/limit 继续取回。"
        "total 是图谱真实命中总数，可能远大于单页条数。"
    ),
)
def answer_evidence(
    answer_id: str,
    request: Request,
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    limit: int = Query(default=100, ge=1, le=500, description="本页最多返回条数"),
) -> AnswerEvidencePage:
    container = request.app.state.container
    page = container.expand_answer_evidence.execute(answer_id, offset=offset, limit=limit)
    return AnswerEvidencePage(
        answer_id=page.answer_id,
        total=page.total,
        offset=page.offset,
        limit=page.limit,
        items=[to_evidence_item(item) for item in page.items],
    )
