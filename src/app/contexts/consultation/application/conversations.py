"""用例：会话列表 / 单个会话详情 / 改名 / 删除。

四个动作都很薄，合在一个文件里而不是各拆一个类：它们共用同一份边界条件
（limit 上限、找不到就 404），拆开反而要在四个地方重复声明。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.model.conversation import Conversation
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.conversation_repository import ConversationRepository
from app.shared.errors import ConversationNotFoundError

logger = logging.getLogger(__name__)

MAX_LIMIT = 100
DEFAULT_LIMIT = 30


@dataclass(frozen=True)
class ConversationDetail:
    """会话 + 它的全部轮次。接口层直接拿这份结构翻译响应。"""

    conversation: Conversation
    turns: list[Answer]


class ListConversations:
    def __init__(self, repository: ConversationRepository) -> None:
        self._repository = repository

    def execute(
        self,
        limit: int = DEFAULT_LIMIT,
        operator: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[Conversation]:
        safe_limit = max(1, min(limit, MAX_LIMIT))
        try:
            return self._repository.list_recent(
                limit=safe_limit,
                operator=(operator or "").strip(),
                keyword=(keyword or "").strip(),
                offset=max(0, int(offset)),
            )
        except TypeError:
            # 只实现旧接口的测试替身 / 自定义仓储：退化为原有语义。
            items = self._repository.list_recent(
                limit=safe_limit, operator=(operator or "").strip()
            )
            return items[max(0, int(offset)):max(0, int(offset)) + safe_limit]

    def count(self, operator: str = "", keyword: str = "") -> int:
        counter = getattr(self._repository, "count_recent", None)
        if counter is None:
            return 0
        try:
            return int(counter(operator=(operator or "").strip(), keyword=(keyword or "").strip()))
        except TypeError:
            return 0


class GetConversation:
    def __init__(
        self,
        conversations: ConversationRepository,
        answers: AnswerRepository,
    ) -> None:
        self._conversations = conversations
        self._answers = answers

    def execute(self, conversation_id: str) -> ConversationDetail:
        conversation = self._conversations.get(conversation_id)
        if conversation is None:
            raise ConversationNotFoundError()
        return ConversationDetail(
            conversation=conversation,
            turns=self._answers.list_by_conversation(conversation_id),
        )


class RenameConversation:
    def __init__(self, repository: ConversationRepository) -> None:
        self._repository = repository

    def execute(self, conversation_id: str, title: str) -> Conversation:
        conversation = self._repository.get(conversation_id)
        if conversation is None:
            raise ConversationNotFoundError()
        conversation.rename(title)
        self._repository.save(conversation)
        return conversation


class DeleteConversation:
    def __init__(
        self,
        conversations: ConversationRepository,
        answers: AnswerRepository,
    ) -> None:
        self._conversations = conversations
        self._answers = answers

    def execute(self, conversation_id: str) -> None:
        if self._conversations.get(conversation_id) is None:
            raise ConversationNotFoundError()
        # 先删轮次再删会话：反过来的话中途失败会留下孤儿轮次，
        # 而孤儿轮次不会被任何列表查询带出来，等于悄悄占着存储
        removed = self._answers.delete_by_conversation(conversation_id)
        self._conversations.delete(conversation_id)
        logger.info("会话 %s 已删除，同时清理 %s 条轮次", conversation_id, removed)
