"""节点变更单仓储（MySQL）。只存流程与属性草稿，不存图谱事实。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.model.knowledge import STATUS_PUBLISHED
from app.contexts.management.domain.model.node_change import NodeChange
from app.contexts.management.domain.port.node import NodeChangeRepository

COLUMNS = (
    "change_id", "label", "name", "properties_json", "status", "review_note",
    "created_by", "published_at", "created_at", "updated_at",
)
SELECT_COLUMNS = ", ".join(f"`{column}`" for column in COLUMNS)


def _row_to_node(row: dict) -> NodeChange:
    try:
        payload = json.loads(row.get("properties_json") or "{}")
    except (TypeError, ValueError):
        payload = {}
    properties = payload.get("properties") or {}
    return NodeChange(
        change_id=row["change_id"],
        label=row["label"],
        name=row["name"],
        properties=properties if isinstance(properties, dict) else {},
        status=row["status"],
        review_note=row.get("review_note") or "",
        created_by=row.get("created_by") or "admin",
        published_at=row.get("published_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MySQLNodeChangeRepository(NodeChangeRepository):
    TABLE = "management_node_changes"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    @staticmethod
    def _filters(status: str, keyword: str, label: str = "") -> tuple[str, list[Any]]:
        clause = ""
        params: list[Any] = []
        if status:
            clause += " AND status = %s"
            params.append(status)
        if label:
            clause += " AND label = %s"
            params.append(label)
        if keyword:
            clause += " AND (name LIKE %s OR change_id LIKE %s)"
            params.extend([f"%{keyword}%", f"%{keyword}%"])
        return clause, params

    def list(
        self,
        status: str = "",
        keyword: str = "",
        limit: int = 20,
        offset: int = 0,
        label: str = "",
    ) -> list[NodeChange]:
        clause, params = self._filters(status, keyword, label)
        sql = (
            f"SELECT {SELECT_COLUMNS} FROM `{self.TABLE}` WHERE 1=1{clause}"
            " ORDER BY updated_at DESC, change_id ASC LIMIT %s OFFSET %s"
        )
        return [
            _row_to_node(row)
            for row in self._mysql.query(sql, tuple([*params, limit, max(0, offset)]))
        ]

    def count(self, status: str = "", keyword: str = "", label: str = "") -> int:
        clause, params = self._filters(status, keyword, label)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` WHERE 1=1{clause}",
            tuple(params),
        )
        return int((row or {}).get("total", 0) or 0)

    def get(self, change_id: str) -> NodeChange | None:
        row = self._mysql.query_one(
            f"SELECT {SELECT_COLUMNS} FROM `{self.TABLE}` WHERE change_id = %s", (change_id,)
        )
        return _row_to_node(row) if row else None

    def find_by_label_name(
        self, label: str, name: str, exclude_change_id: str = ""
    ) -> NodeChange | None:
        sql = f"SELECT {SELECT_COLUMNS} FROM `{self.TABLE}` WHERE label = %s AND name = %s"
        params: list[Any] = [label, name]
        if exclude_change_id:
            sql += " AND change_id <> %s"
            params.append(exclude_change_id)
        sql += " LIMIT 1"
        row = self._mysql.query_one(sql, tuple(params))
        return _row_to_node(row) if row else None

    def save(self, node: NodeChange) -> None:
        node.updated_at = datetime.now()
        payload = json.dumps(node.payload(), ensure_ascii=False)
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(change_id, label, name, properties_json, status, review_note, created_by, "
            "published_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE label=VALUES(label), name=VALUES(name), "
            "properties_json=VALUES(properties_json), status=VALUES(status), "
            "review_note=VALUES(review_note), published_at=VALUES(published_at), "
            "updated_at=VALUES(updated_at)",
            (
                node.change_id,
                node.label,
                node.name,
                payload,
                node.status,
                node.review_note,
                node.created_by,
                node.published_at,
                node.created_at,
                node.updated_at,
            ),
        )

    def delete(self, change_id: str) -> None:
        self._mysql.execute(f"DELETE FROM `{self.TABLE}` WHERE change_id = %s", (change_id,))

    def delete_published_by_label_name(self, label: str, name: str) -> int:
        # 只删除与图谱事实对应的已发布记录；草稿 / 待审 / 已驳回记录属于流程数据，保留。
        return int(
            self._mysql.execute(
                f"DELETE FROM `{self.TABLE}` WHERE label = %s AND name = %s AND status = %s",
                (label, name, STATUS_PUBLISHED),
            )
        )
