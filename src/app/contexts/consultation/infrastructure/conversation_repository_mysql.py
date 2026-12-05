"""MySQL 仓储：Conversation 聚合 → conversations 表。

与会话轮次（qa_answer_records）分表存放，理由写在端口里：列表页只要会话自身
字段，不该为了画一行去捞轮次。两张表靠 conversation_id 关联。
"""

from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.domain.model.conversation import Conversation, UNTITLED
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient

TABLE = "conversations"

UPSERT_SQL = f"""
INSERT INTO {TABLE}
    (conversation_id, title, operator, turn_count, last_question,
     created_at, updated_at)
VALUES
    (%(conversation_id)s, %(title)s, %(operator)s, %(turn_count)s, %(last_question)s,
     %(created_at)s, %(updated_at)s)
ON DUPLICATE KEY UPDATE
    title = VALUES(title),
    operator = VALUES(operator),
    turn_count = VALUES(turn_count),
    last_question = VALUES(last_question),
    updated_at = VALUES(updated_at)
"""


class MySQLConversationRepository:
    def __init__(self, client: MySQLClient) -> None:
        self._client = client

    def save(self, conversation: Conversation) -> None:
        self._client.execute(UPSERT_SQL, self._to_row(conversation))

    def get(self, conversation_id: str) -> Conversation | None:
        row = self._client.query_one(
            f"SELECT * FROM {TABLE} WHERE conversation_id = %s", (conversation_id,)
        )
        return self._to_conversation(row) if row else None

    @staticmethod
    def _filters(operator: str = "", keyword: str = "") -> tuple[str, list]:
        # 0 轮的空壳不进列表：那是「点了新建但没提问」留下的，列出来只是噪音
        clauses: list[str] = ["turn_count > 0"]
        params: list = []
        if operator:
            clauses.append("operator = %s")
            params.append(operator)
        needle = (keyword or "").strip()
        if needle:
            like = f"%{needle}%"
            clauses.append("(title LIKE %s OR last_question LIKE %s)")
            params.extend([like, like])
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        return where, params

    def list_recent(
        self,
        limit: int = 30,
        operator: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[Conversation]:
        where, params = self._filters(operator, keyword)
        params.extend([max(1, min(int(limit), 100)), max(0, int(offset))])
        rows = self._client.query(
            f"SELECT * FROM {TABLE} {where}ORDER BY updated_at DESC LIMIT %s OFFSET %s",
            tuple(params),
        )
        return [self._to_conversation(row) for row in rows]

    def count_recent(self, operator: str = "", keyword: str = "") -> int:
        where, params = self._filters(operator, keyword)
        row = self._client.query_one(
            f"SELECT COUNT(*) AS total FROM {TABLE} {where}", tuple(params)
        )
        return int(row["total"]) if row else 0

    def delete(self, conversation_id: str) -> None:
        self._client.execute(f"DELETE FROM {TABLE} WHERE conversation_id = %s", (conversation_id,))

    # ------------------------------------------------------------------ 映射
    @staticmethod
    def _to_row(conversation: Conversation) -> dict:
        now = datetime.now()
        return {
            "conversation_id": conversation.conversation_id,
            "title": conversation.title or UNTITLED,
            "operator": conversation.operator or None,
            "turn_count": conversation.turn_count,
            "last_question": conversation.last_question or "",
            "created_at": conversation.created_at or now,
            "updated_at": conversation.updated_at or now,
        }

    @staticmethod
    def _to_conversation(row: dict) -> Conversation:
        return Conversation(
            conversation_id=row["conversation_id"],
            title=row.get("title") or UNTITLED,
            operator=row.get("operator") or "",
            turn_count=row.get("turn_count") or 0,
            last_question=row.get("last_question") or "",
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )
