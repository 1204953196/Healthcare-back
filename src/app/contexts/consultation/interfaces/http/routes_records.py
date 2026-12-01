"""路由：问答历史与审核。

三个接口对应咨询人员的实际动作：
    GET  /qa/records                       翻历史，看看哪些还没审
    GET  /qa/records/{id}                  打开一条，逐条看依据
    POST /qa/records/{id}/review           通过并定稿，或者驳回
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.contexts.consultation.application.review_answer import ReviewAction
from app.contexts.consultation.domain.model.answer import ReviewStatus
from app.contexts.consultation.interfaces.http.mappers import to_answer_record
from app.contexts.consultation.interfaces.http.schemas import AnswerRecord, AnswerRecordList, ReviewRequest

router = APIRouter(prefix="/qa/records", tags=["历史与审核"])


@router.get(
    "",
    response_model=AnswerRecordList,
    summary="查看问答历史",
    description="按创建时间倒序返回。可按审核状态过滤，只传 pending 就只看待审核的。",
)
def list_records(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100, description="返回条数"),
    review_status: ReviewStatus | None = Query(default=None, description="审核状态过滤"),
) -> AnswerRecordList:
    container = request.app.state.container
    answers = container.list_answers.execute(limit=limit, review_status=review_status)
    return AnswerRecordList(total=len(answers), items=[to_answer_record(item) for item in answers])


@router.get(
    "/{answer_id}",
    response_model=AnswerRecord,
    summary="查看单条记录",
    description="含完整依据，用于审核前核对。",
)
def get_record(answer_id: str, request: Request) -> AnswerRecord:
    container = request.app.state.container
    return to_answer_record(container.get_answer.execute(answer_id))


@router.post(
    "/{answer_id}/review",
    response_model=AnswerRecord,
    summary="审核回答",
    description="approve=通过并定稿对外回复（content 留空则沿用系统回答）；reject=驳回并写明原因。",
)
def review_record(answer_id: str, payload: ReviewRequest, request: Request) -> AnswerRecord:
    container = request.app.state.container
    answer = container.review_answer.execute(
        answer_id,
        action=ReviewAction(payload.action),
        reviewer=payload.reviewer,
        content=payload.content,
    )
    return to_answer_record(answer)
