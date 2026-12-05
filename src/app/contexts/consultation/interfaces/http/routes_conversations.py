"""路由：会话（多轮智能问答助手）。

接口分两组：

    会话管理  建 / 列 / 查 / 改名 / 删              —— 普通 JSON
    发消息    POST /conversations/{id}/messages        —— SSE 流

为什么发消息用 SSE 而不是 WebSocket：这是单向推送、一问一答的场景，
SSE 走普通 HTTP、能复用现有的鉴权与网关、断了浏览器自己会重连；
WebSocket 要维护双向连接和心跳，对「咨询人员手动提问」的频率是浪费。

事件协议（前端按 event 名分派）：

    start  {answer_id, conversation_id, turn_index, question}
    meta   {answer_id, evidence[], retrieval, reliability}
    delta  {text}
    done   {turn, conversation}
    error  {code, message}

错误用事件而不是 HTTP 状态码：响应一旦开始推送，状态码就已经发出去了。
所以协议里必须留一条错误通道，否则前端只能看到「流突然断了」。
"""

from __future__ import annotations

import json
import logging
from typing import Iterator

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.contexts.consultation.application.chat_turn import ChatEvent
from app.contexts.consultation.interfaces.http.mappers import (
    to_conversation_detail,
    to_conversation_summary,
    to_stream_evidence,
    to_turn_item,
)
from app.contexts.consultation.interfaces.http.schemas import (
    ConversationDetail,
    ConversationList,
    ConversationSummary,
    CreateConversationRequest,
    RenameConversationRequest,
    SendMessageRequest,
)
from app.contexts.consultation.interfaces.http.security import require_consult_access

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/conversations",
    tags=["智能助手"],
    # 会话 / 问答是公网可达的入口：统一令牌校验 + 按 IP 限流（TC-069）。
    dependencies=[Depends(require_consult_access)],
)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    # Nginx 默认会缓冲响应，缓冲住 SSE 等于把流式变成「最后一次性返回」
    "X-Accel-Buffering": "no",
}


# --------------------------------------------------------------------------- #
# 会话管理
# --------------------------------------------------------------------------- #
@router.post(
    "",
    response_model=ConversationSummary,
    status_code=201,
    summary="新建会话",
    description="先建会话再发消息：前端拿到 id 之后，发消息就是一个纯 POST，不用处理「首条消息顺手建会话」的分支。",
)
def create_conversation(payload: CreateConversationRequest, request: Request) -> ConversationSummary:
    container = request.app.state.container
    conversation = container.start_conversation.execute(
        operator=payload.operator, title=payload.title
    )
    return to_conversation_summary(conversation)


@router.get(
    "",
    response_model=ConversationList,
    summary="会话列表",
    description="按最近活动倒序，支持按发起人过滤、关键词模糊查询与服务端分页。",
)
def list_conversations(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    operator: str = Query(default="", max_length=64),
    keyword: str = Query(default="", max_length=120, description="标题 / 最近一问"),
) -> ConversationList:
    container = request.app.state.container
    use_case = container.list_conversations
    items = use_case.execute(
        limit=limit, operator=operator, keyword=keyword, offset=offset
    )
    total = use_case.count(operator=operator, keyword=keyword)
    return ConversationList(
        total=max(total, len(items)),
        items=[to_conversation_summary(i) for i in items],
    )


@router.get(
    "/{conversation_id}",
    response_model=ConversationDetail,
    summary="会话详情",
    description="含全部轮次、依据与引用，用于回看这段咨询。",
)
def get_conversation(conversation_id: str, request: Request) -> ConversationDetail:
    container = request.app.state.container
    detail = container.get_conversation.execute(conversation_id)
    # 「另有 N 项」要在展示前核对还能不能取到：历史记录的总数是快照，图谱会变。
    # 取不到就把这个入口收掉，而不是等用户点了才告诉他「没有了」。
    expand = getattr(container, "expand_answer_evidence", None)
    return to_conversation_detail(
        detail,
        truncation_verifier=expand.has_more if expand is not None else None,
    )


@router.patch(
    "/{conversation_id}",
    response_model=ConversationSummary,
    summary="重命名会话",
)
def rename_conversation(
    conversation_id: str, payload: RenameConversationRequest, request: Request
) -> ConversationSummary:
    container = request.app.state.container
    return to_conversation_summary(
        container.rename_conversation.execute(conversation_id, payload.title)
    )


@router.delete(
    "/{conversation_id}",
    status_code=204,
    summary="删除会话",
    description="连同这段会话的全部轮次一起删除。",
)
def delete_conversation(conversation_id: str, request: Request) -> Response:
    container = request.app.state.container
    container.delete_conversation.execute(conversation_id)
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# 发消息（SSE）
# --------------------------------------------------------------------------- #
@router.post(
    "/{conversation_id}/messages",
    summary="发送一条消息，流式返回本轮回答",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "SSE 事件流：start / meta / delta / done / error",
        }
    },
)
def send_message(
    conversation_id: str, payload: SendMessageRequest, request: Request
) -> StreamingResponse:
    container = request.app.state.container
    events = container.chat_turn.stream(
        conversation_id, payload.question, payload.operator
    )
    return _SSEStreamingResponse(
        events,
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


class _SSEStreamingResponse(StreamingResponse):
    """SSE 响应：连接结束时确定性地关闭上游生成器。

    Starlette 对同步生成器只做 next()，从不 close()（见 iterate_in_threadpool）。
    客户端点「停止」或网络断开时，那个生成器就被丢在一边，ChatTurn 里
    「GeneratorExit → 把已生成的部分落库」的分支永远等不到执行——那一轮凭空消失，
    下一轮也就没有上下文可继承（表现为追问答非所问，像「上下文没生效」）。

    这里在 ASGI 调用结束时统一 close 一次：正常跑完的生成器 close 是空操作，
    中途断开的生成器会在这里走完落库逻辑。
    """

    def __init__(self, events: Iterator[ChatEvent], *, media_type: str, headers: dict) -> None:
        # 原始生成器要单独留一份引用：父类会把 _event_stream 包装成异步迭代器
        self._events = events
        super().__init__(_event_stream(events), media_type=media_type, headers=headers)

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        try:
            await super().__call__(scope, receive, send)
        finally:
            _close_quietly(self._events)


def _close_quietly(events: Iterator[ChatEvent]) -> None:
    """关闭事件生成器，顺带把「中断落库」里可能抛的异常吃掉。

    连接断开是常态（用户点停止、切页面），不该在日志里刷成错误；
    但落库失败必须留下痕迹，否则半截回答丢了都不知道。
    """
    close = getattr(events, "close", None)
    if close is None:
        return
    try:
        close()
    except ValueError:
        # 生成器正在另一个线程里执行（断开恰好发生在 next() 途中），这一轮的
        # 半截内容只能留在前端；下一轮仍会正常带上历史
        logger.warning("流式生成器仍在执行，跳过关闭")
    except Exception:
        logger.exception("关闭流式生成器失败，半截回答可能未落库")


def _event_stream(events: Iterator[ChatEvent]) -> Iterator[str]:
    """把 ChatEvent 编码成 SSE 文本。

    异常兜底放在这里而不是用例里：生成器已经推出去了半段正文，
    此时只能补一条 error 事件把话说完，无法再改 HTTP 状态码。
    """
    try:
        for event in events:
            name, data = _encode(event)
            yield f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    except Exception:
        logger.exception("会话流式响应异常")
        yield (
            "event: error\n"
            'data: {"code": "internal_error", "message": "服务暂时不可用，请稍后再试。"}\n\n'
        )


def _encode(event: ChatEvent) -> tuple[str, dict]:
    """领域对象在这里翻译成前端能直接渲染的结构。"""
    if event.kind == "done":
        answer = event.data["answer"]
        conversation = event.data["conversation"]
        return "done", {
            "turn": to_turn_item(answer).model_dump(mode="json"),
            "conversation": to_conversation_summary(conversation).model_dump(mode="json"),
        }

    if event.kind == "meta":
        data = event.data
        return "meta", {
            "answer_id": data["answer_id"],
            "evidence": [item.model_dump() for item in to_stream_evidence(data["evidence"])],
            "evidence_total": data.get("evidence_total", len(data["evidence"])),
            "evidence_truncated": data.get("evidence_truncated", False),
            "retrieval": data["retrieval"],
            "reliability": data["reliability"],
        }

    # start / delta / error 的数据本来就是纯标量
    return event.kind, event.data
