"""管理操作审计仓储。detail 只写摘要，不写令牌或密钥。

列表接口支持服务端分页与模糊查询：keyword 同时匹配动作、操作人、
对象标识与摘要 JSON，避免前端把几百条日志全拉下来再过滤。
"""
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

    @staticmethod
    def _filters(action: str = "", keyword: str = "") -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        if action:
            clauses.append("action = %s")
            params.append(action)
        needle = (keyword or "").strip()
        if needle:
            like = f"%{needle}%"
            clauses.append(
                "(action LIKE %s OR operator LIKE %s OR target_type LIKE %s "
                "OR target_id LIKE %s OR detail_json LIKE %s)"
            )
            params.extend([like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        return where, params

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

    def list(
        self,
        limit: int = 50,
        action: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[dict]:
        where, params = self._filters(action, keyword)
        params.extend([max(1, min(int(limit), 200)), max(0, int(offset))])
        rows = self._mysql.query(
            f"SELECT * FROM `{self.TABLE}` {where}"
            "ORDER BY created_at DESC, log_id DESC LIMIT %s OFFSET %s",
            tuple(params),
        )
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

    def count(self, action: str = "", keyword: str = "") -> int:
        where, params = self._filters(action, keyword)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` {where}", tuple(params)
        )
        return int(row["total"]) if row else 0
