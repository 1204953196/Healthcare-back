"""带降级兜底的会话 / 问答记录仓储（TC-048）。

MySQL 只是增强能力：健康检查已经把它判成 degraded 而不是 down，但此前
「会话创建 / 读取」仍直连 MySQL，停库后前端的多轮主链路根本发不出问题。
这一层把持久化变成「能写就写库、写不进去先落进程内」，让问答主链路在
数据库故障期间照常可用；库恢复后新写入自然回到 MySQL。

三条取舍：

1. **写穿到内存。** 每条成功写入也镜像一份到进程内，否则「先正常、后停库」
   时，停机前创建的会话在兜底存储里根本找不到。
2. **读优先查库。** 库能读就以库为准（可能包含本进程之外的记录）；只有读
   失败才退回内存。查不到（None）不算失败，不触发兜底。
3. **只在首次失败时打日志。** 停库期间每个请求都打一遍堆栈会把日志淹没，
   但完全静默又会让运维以为一切正常。
"""

from __future__ import annotations

import logging
import threading

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.model.conversation import Conversation
from app.contexts.consultation.infrastructure.memory_answer_repository import (
    InMemoryAnswerRepository,
)
from app.contexts.consultation.infrastructure.memory_conversation_repository import (
    InMemoryConversationRepository,
)

logger = logging.getLogger(__name__)

# 降级镜像只保留最近这些条：兜底用，不做第二份数据库
MAX_MIRROR_CONVERSATIONS = 200
MAX_MIRROR_ANSWERS = 500


class _DegradeState:
    """记录「当前是否已降级」，用于日志只打一次。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._warned = False

    def warn_once(self, subject: str, exc: Exception) -> None:
        with self._lock:
            if self._warned:
                return
            self._warned = True
        logger.warning(
            "%s 不可用，问答记录与会话临时改写入进程内存储；恢复后新数据继续落库。（%s）",
            subject,
            type(exc).__name__,
            exc_info=True,
        )


    @property
    def warned(self) -> bool:
        return self._warned


class FailoverConversationRepository:
    """ConversationRepository 的降级包装。"""

    def __init__(
        self,
        primary,
        fallback: InMemoryConversationRepository | None = None,
        *,
        subject: str = "会话存储(MySQL)",
    ) -> None:
        self._primary = primary
        self._fallback = fallback or InMemoryConversationRepository(
            max_items=MAX_MIRROR_CONVERSATIONS
        )
        self._state = _DegradeState()
        self._subject = subject

    @property
    def degraded(self) -> bool:
        return self._state.warned

    def save(self, conversation: Conversation) -> None:
        self._fallback.save(conversation)
        try:
            self._primary.save(conversation)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)

    def get(self, conversation_id: str) -> Conversation | None:
        try:
            item = self._primary.get(conversation_id)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
            return self._fallback.get(conversation_id)
        if item is not None:
            self._fallback.save(item)
            return item
        return self._fallback.get(conversation_id)

    def list_recent(
        self,
        limit: int = 30,
        operator: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[Conversation]:
        try:
            return self._primary.list_recent(
                limit=limit, operator=operator, keyword=keyword, offset=offset
            )
        except TypeError:
            # 旧仓储没有 keyword / offset 形参
            try:
                return self._primary.list_recent(limit=limit, operator=operator)
            except Exception as exc:
                self._state.warn_once(self._subject, exc)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
        return self._fallback.list_recent(
            limit=limit, operator=operator, keyword=keyword, offset=offset
        )

    def count_recent(self, operator: str = "", keyword: str = "") -> int:
        try:
            return int(self._primary.count_recent(operator=operator, keyword=keyword))
        except TypeError:
            try:
                return int(self._primary.count_recent(operator=operator))
            except Exception as exc:
                self._state.warn_once(self._subject, exc)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
        return self._fallback.count_recent(operator=operator, keyword=keyword)

    def delete(self, conversation_id: str) -> None:
        self._fallback.delete(conversation_id)
        try:
            self._primary.delete(conversation_id)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)


class FailoverAnswerRepository:
    """AnswerRepository 的降级包装，语义同上。"""

    def __init__(
        self,
        primary,
        fallback: InMemoryAnswerRepository | None = None,
        *,
        subject: str = "问答记录存储(MySQL)",
    ) -> None:
        self._primary = primary
        self._fallback = fallback or InMemoryAnswerRepository(max_items=MAX_MIRROR_ANSWERS)
        self._state = _DegradeState()
        self._subject = subject

    @property
    def degraded(self) -> bool:
        return self._state.warned

    def save(self, answer: Answer) -> None:
        self._fallback.save(answer)
        try:
            self._primary.save(answer)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)

    def get(self, answer_id: str) -> Answer | None:
        try:
            item = self._primary.get(answer_id)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
            return self._fallback.get(answer_id)
        if item is not None:
            self._fallback.save(item)
            return item
        return self._fallback.get(answer_id)

    def list_recent(self, limit: int = 20) -> list[Answer]:
        try:
            return self._primary.list_recent(limit=limit)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
        return self._fallback.list_recent(limit=limit)

    def list_by_conversation(self, conversation_id: str) -> list[Answer]:
        try:
            return self._primary.list_by_conversation(conversation_id)
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
        return self._fallback.list_by_conversation(conversation_id)

    def delete_by_conversation(self, conversation_id: str) -> int:
        self._fallback.delete_by_conversation(conversation_id)
        try:
            return int(self._primary.delete_by_conversation(conversation_id))
        except Exception as exc:
            self._state.warn_once(self._subject, exc)
        return 0
