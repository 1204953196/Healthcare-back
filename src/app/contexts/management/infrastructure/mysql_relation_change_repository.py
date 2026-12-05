"""关系变更单仓储（MySQL）。每条边是独立记录，互不覆盖。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.model.knowledge import STATUS_PUBLISHED, NodeRef
from app.contexts.management.domain.model.relation_change import RelationChange
from app.contexts.management.domain.port.relation import RelationChangeRepository

COLUMNS = (
    "change_id", "source_label", "source_name", "relation_type", "target_label",
    "target_name", "status", "review_note", "created_by", "published_at",
    "created_at", "updated_at",
)
SELECT_COLUMNS = ", ".join(f"`{column}`" for column in COLUMNS)


def _row_to_relation(row: dict) -> RelationChange:
    return RelationChange(
        change_id=row["change_id"],
        source=NodeRef(label=row["source_label"], name=row["source_name"]),
        type=row["relation_type"],
        target=NodeRef(label=row["target_label"], name=row["target_name"]),
        status=row["status"],
        review_note=row.get("review_note") or "",
        created_by=row.get("created_by") or "admin",
        published_at=row.get("published_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MySQLRelationChangeRepository(RelationChangeRepository):
    TABLE = "management_relation_changes"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    @staticmethod
    def _filters(
        status: str, keyword: str, source_label: str, relation_type: str
    ) -> tuple[str, list[Any]]:
        clause = ""
        params: list[Any] = []
        if status:
            clause += " AND status = %s"
            params.append(status)
        if source_label:
            clause += " AND source_label = %s"
            params.append(source_label)
        if relation_type:
            clause += " AND relation_type = %s"
            params.append(relation_type)
        if keyword:
            clause += (
                " AND (source_name LIKE %s OR target_name LIKE %s OR change_id LIKE %s)"
            )
            params.extend([f"%{keyword}%"] * 3)
        return clause, params

    def list(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[RelationChange]:
        clause, params = self._filters(status, keyword, source_label, relation_type)
        sql = (
            f"SELECT {SELECT_COLUMNS} FROM `{self.TABLE}` WHERE 1=1{clause}"
            " ORDER BY updated_at DESC, change_id ASC LIMIT %s OFFSET %s"
        )
        return [
            _row_to_relation(row)
            for row in self._mysql.query(sql, tuple([*params, limit, max(0, offset)]))
        ]

    def count(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
    ) -> int:
        clause, params = self._filters(status, keyword, source_label, relation_type)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` WHERE 1=1{clause}",
            tuple(params),
        )
        return int((row or {}).get("total", 0) or 0)

    def get(self, change_id: str) -> RelationChange | None:
        row = self._mysql.query_one(
            f"SELECT {SELECT_COLUMNS} FROM `{self.TABLE}` WHERE change_id = %s", (change_id,)
        )
        return _row_to_relation(row) if row else None

    def save(self, change: RelationChange) -> None:
        change.updated_at = datetime.now()
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(change_id, source_label, source_name, relation_type, target_label, target_name, "
            "status, review_note, created_by, published_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE source_label=VALUES(source_label), "
            "source_name=VALUES(source_name), relation_type=VALUES(relation_type), "
            "target_label=VALUES(target_label), target_name=VALUES(target_name), "
            "status=VALUES(status), review_note=VALUES(review_note), "
            "published_at=VALUES(published_at), updated_at=VALUES(updated_at)",
            (
                change.change_id,
                change.source.label,
                change.source.name,
                change.type,
                change.target.label,
                change.target.name,
                change.status,
                change.review_note,
                change.created_by,
                change.published_at,
                change.created_at,
                change.updated_at,
            ),
        )

    def delete(self, change_id: str) -> None:
        self._mysql.execute(f"DELETE FROM `{self.TABLE}` WHERE change_id = %s", (change_id,))

    def delete_by_endpoint(self, label: str, name: str) -> int:
        # 关系两端任一命中就属于「该节点的相关关系」，删除节点时必须一起清掉。
        return int(
            self._mysql.execute(
                f"DELETE FROM `{self.TABLE}` WHERE "
                "(source_label = %s AND source_name = %s) OR "
                "(target_label = %s AND target_name = %s)",
                (label, name, label, name),
            )
        )

    def delete_published_by_edge(
        self,
        source_label: str,
        source_name: str,
        relation_type: str,
        target_label: str,
        target_name: str,
    ) -> int:
        return int(
            self._mysql.execute(
                f"DELETE FROM `{self.TABLE}` WHERE source_label = %s AND source_name = %s "
                "AND relation_type = %s AND target_label = %s AND target_name = %s "
                "AND status = %s",
                (
                    source_label,
                    source_name,
                    relation_type,
                    target_label,
                    target_name,
                    STATUS_PUBLISHED,
                ),
            )
        )
