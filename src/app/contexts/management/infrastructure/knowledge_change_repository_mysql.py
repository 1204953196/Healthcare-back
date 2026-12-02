"""知识变更单仓储（MySQL）。只存流程，不存知识事实。"""
from __future__ import annotations

import json
from datetime import datetime

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.model.knowledge import KnowledgeChange, Relation
from app.contexts.management.domain.port.knowledge import KnowledgeChangeRepository


def _row_to_change(row: dict) -> KnowledgeChange:
    try:
        payload = json.loads(row.get("payload_json") or "{}")
    except (TypeError, ValueError):
        payload = {}
    properties = payload.get("properties") or {}
    relations = [Relation.from_dict(item) for item in (payload.get("relations") or [])]
    return KnowledgeChange(
        change_id=row["change_id"],
        label=row["label"],
        name=row["name"],
        properties=properties if isinstance(properties, dict) else {},
        relations=relations,
        status=row["status"],
        review_note=row.get("review_note") or "",
        created_by=row.get("created_by") or "admin",
        published_at=row.get("published_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MySQLKnowledgeChangeRepository(KnowledgeChangeRepository):
    TABLE = "management_knowledge_changes"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def list(self, status: str = "", keyword: str = "", limit: int = 50) -> list[KnowledgeChange]:
        sql = f"SELECT * FROM `{self.TABLE}` WHERE 1=1"
        params: list = []
        if status:
            sql += " AND status = %s"
            params.append(status)
        if keyword:
            sql += " AND (name LIKE %s OR change_id LIKE %s)"
            params.extend([f"%{keyword}%", f"%{keyword}%"])
        sql += " ORDER BY updated_at DESC LIMIT %s"
        params.append(limit)
        return [_row_to_change(row) for row in self._mysql.query(sql, tuple(params))]

    def get(self, change_id: str) -> KnowledgeChange | None:
        row = self._mysql.query_one(
            f"SELECT * FROM `{self.TABLE}` WHERE change_id = %s", (change_id,)
        )
        return _row_to_change(row) if row else None

    def save(self, change: KnowledgeChange) -> None:
        change.updated_at = datetime.now()
        payload = json.dumps(change.payload(), ensure_ascii=False)
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(change_id, label, name, payload_json, status, review_note, created_by, "
            "published_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE label=VALUES(label), name=VALUES(name), "
            "payload_json=VALUES(payload_json), status=VALUES(status), "
            "review_note=VALUES(review_note), published_at=VALUES(published_at), "
            "updated_at=VALUES(updated_at)",
            (
                change.change_id,
                change.label,
                change.name,
                payload,
                change.status,
                change.review_note,
                change.created_by,
                change.published_at,
                change.created_at,
                change.updated_at,
            ),
        )

    def delete(self, change_id: str) -> None:
        self._mysql.execute(
            f"DELETE FROM `{self.TABLE}` WHERE change_id = %s", (change_id,)
        )
