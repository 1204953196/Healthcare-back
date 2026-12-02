"""文献元数据仓储。

文件本身在 docs/（事实源），这张表只记上传时间、大小与最近一次索引结果。
目录里有、表里没有的文件也会列出来（老文献不会被管理端隐藏）。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.config import PROJECT_ROOT
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.port.documents import DocumentRepository

DOCS_DIR = PROJECT_ROOT / "docs"


class MySQLDocumentRepository(DocumentRepository):
    TABLE = "management_documents"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def list(self) -> list[dict]:
        meta = {
            row["filename"]: row
            for row in self._mysql.query(f"SELECT * FROM `{self.TABLE}`")
        }
        items: list[dict] = []
        for path in sorted(DOCS_DIR.glob("*.pdf")):
            row = meta.get(path.name, {})
            items.append(
                {
                    "filename": path.name,
                    "size_bytes": path.stat().st_size,
                    "chunks": row.get("chunks", 0),
                    "index_version": row.get("index_version", ""),
                    "uploaded_by": row.get("uploaded_by", ""),
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                }
            )
        return items

    def get(self, filename: str) -> dict | None:
        row = self._mysql.query_one(
            f"SELECT * FROM `{self.TABLE}` WHERE filename = %s", (filename,)
        )
        return row

    def upsert(self, filename: str, size_bytes: int, chunks: int, index_version: str) -> None:
        self.upsert_many(
            [
                {
                    "filename": filename,
                    "size_bytes": size_bytes,
                    "chunks": chunks,
                    "index_version": index_version,
                }
            ]
        )

    def upsert_many(self, items: list[dict]) -> None:
        if not items:
            return
        now = datetime.now()
        values_sql = ", ".join(["(%s, %s, %s, %s, %s, %s, %s)"] * len(items))
        params: list = []
        for item in items:
            params.extend(
                (
                    item["filename"],
                    item["size_bytes"],
                    item.get("uploaded_by") or "admin",
                    item["chunks"],
                    item["index_version"],
                    item.get("created_at") or now,
                    now,
                )
            )
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(filename, size_bytes, uploaded_by, chunks, index_version, created_at, updated_at) "
            f"VALUES {values_sql} "
            "ON DUPLICATE KEY UPDATE size_bytes=VALUES(size_bytes), chunks=VALUES(chunks), "
            "index_version=VALUES(index_version), updated_at=VALUES(updated_at)",
            tuple(params),
        )

    def delete(self, filename: str) -> None:
        self._mysql.execute(
            f"DELETE FROM `{self.TABLE}` WHERE filename = %s", (filename,)
        )
