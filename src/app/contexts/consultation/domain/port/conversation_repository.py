"""会话仓储端口。

和 AnswerRepository 一样，只管存取，不含业务规则。
会话与轮次是两张表、两个仓储：会话的列表页只需要会话自身字段（标题、
轮次），不该为了画一行列表去把几百条轮次捞出来。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.conversation import Conversation


class ConversationRepository(Protocol):
    def save(self, conversation: Conversation) -> None:
        """新增或覆盖（按 conversation_id）。"""
        ...

    def get(self, conversation_id: str) -> Conversation | None:
        """取一段会话，取不到返回 None。"""
        ...

    def list_recent(
        self,
        limit: int = 30,
        operator: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[Conversation]:
        """按最近活动倒序，只返回真正聊过的会话（至少 1 轮）。

        operator 非空时只看这个人的会话；keyword 模糊匹配标题与最近一问。
        0 轮的会话是「点了新建但没提问」留下的空壳，列出来只是噪音；
        用户真要找回它也只需知道 id，详情接口照常可取。
        """
        ...

    def count_recent(self, operator: str = "", keyword: str = "") -> int:
        """当前筛选条件下的会话总数，用于服务端分页。"""
        ...

    def delete(self, conversation_id: str) -> None:
        """删除会话本身。轮次由 AnswerRepository 一并清理。"""
        ...
