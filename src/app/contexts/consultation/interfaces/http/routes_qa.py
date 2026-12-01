"""路由：问答（FR-001 ~ FR-003）。

接口层只做三件事：收参数、调用例、把领域对象翻译成响应。
翻译逻辑放在 mappers.py，历史与审核两个接口复用同一套。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.contexts.consultation.interfaces.http.mappers import to_ask_response
from app.contexts.consultation.interfaces.http.schemas import AskRequest, AskResponse

router = APIRouter(prefix="/qa", tags=["问答"])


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
