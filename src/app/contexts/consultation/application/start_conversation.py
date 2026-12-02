"""用例：新建一段咨询会话。

会话可以在提问之前就建好（前端「+ 新对话」按钮），所以这里允许空会话。
好处是前端拿到 conversation_id 之后，流式接口就是一个纯 POST，
不用再处理「第一条消息要不要顺手建会话」这种分支。
"""

from __future__ import annotations

import uuid

from app.contexts.consultation.domain.model.conversation import Conversation
from app.contexts.consultation.domain.port.conversation_repository import ConversationRepository


class StartConversation:
    def __init__(self, repository: ConversationRepository) -> None:
        self._repository = repository

    def execute(self, operator: str = "", title: str = "") -> Conversation:
        conversation = Conversation.start(
            conversation_id=uuid.uuid4().hex,
            operator=operator,
            title=title,
        )
        self._repository.save(conversation)
        return conversation
