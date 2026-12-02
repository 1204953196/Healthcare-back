"""管理操作审计仓储。detail 只写摘要，不写令牌或密钥。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.port.config import AuditRepository


class MySQLAuditRepository(AuditRepository):
    TABLE = "management_audit_logs"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def append(
        self,
        action: str,
        target_type: str = "",
        target_id: str = "",
        detail: dict | None = None,
        operator: str = "admin",
    ) -> None:
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(log_id, operator, action, target_type, target_id, detail_json, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                uuid.uuid4().hex,
                operator,
                action,
                target_type,
                target_id[:128],
                json.dumps(detail or {}, ensure_ascii=False),
                datetime.now(),
            ),
        )

    def list(self, limit: int = 50, action: str = "") -> list[dict]:
        sql = f"SELECT * FROM `{self.TABLE}`"
        params: tuple = ()
        if action:
            sql += " WHERE action = %s"
            params = (action,)
        sql += " ORDER BY created_at DESC LIMIT %s"
        rows = self._mysql.query(sql, (*params, limit))
        return [
            {
                "log_id": row["log_id"],
                "operator": row["operator"],
                "action": row["action"],
                "target_type": row["target_type"],
                "target_id": row["target_id"],
                "detail": row.get("detail_json") or "{}",
                "created_at": row["created_at"],
            }
            for row in rows
        ]
