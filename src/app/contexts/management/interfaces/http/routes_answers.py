"""问答排查接口：按条件检索回答，查看检索轨迹与接地校验。"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.contexts.management.interfaces.http.auth import (
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import AnswerTraceDetail, AnswerTraceList
from app.shared.errors import AnswerNotFoundError

router = APIRouter(prefix="/answers", tags=["管理后台·问答排查"])

GUARDS = [
    Depends(require_permission("audit")),
    Depends(require_management_storage),
]


@router.get(
    "",
    response_model=AnswerTraceList,
    summary="回答检索",
    description="按问题/回答、状态、可靠性、提问人、会话与时间范围检索；含检索轨迹与接地结论。",
    dependencies=GUARDS,
)
def list_answers(
    request: Request,
    keyword: str = Query(default="", max_length=128, description="问题 / 回答 / answer_id 模糊匹配"),
    status: str = Query(default="", max_length=20, description="answered/insufficient/degraded/failed"),
    reliability: str = Query(default="", max_length=20, description="supported/partial/insufficient"),
    operator: str = Query(default="", max_length=64),
    conversation_id: str = Query(default="", max_length=64),
    created_from: str = Query(default="", description="ISO 时间，包含"),
    created_to: str = Query(default="", description="ISO 时间，包含"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> AnswerTraceList:
    result = request.app.state.container.mgmt_list_answers.execute(
        keyword=keyword,
        status=status,
        reliability=reliability,
        operator=operator,
        conversation_id=conversation_id,
        created_from=_parse_time(created_from, "created_from"),
        created_to=_parse_time(created_to, "created_to"),
        limit=limit,
        offset=offset,
    )
    return AnswerTraceList(total=int(result["total"]), items=result["items"])


@router.get(
    "/{answer_id}",
    response_model=AnswerTraceDetail,
    summary="回答详情",
    description="返回完整正文、依据清单、检索轨迹与接地校验结论。",
    dependencies=GUARDS,
)
def get_answer(request: Request, answer_id: str) -> AnswerTraceDetail:
    result = request.app.state.container.mgmt_get_answer.detail(answer_id)
    if result is None:
        raise AnswerNotFoundError()
    return AnswerTraceDetail(**result)


def _parse_time(value: str, field: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{field} 不是合法的 ISO 时间") from exc
