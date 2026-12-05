"""文献元数据仓储。

正文只存向量库，这张表存文献名称与最近一次索引结果。
列表不再扫描目录：是否展示由管理用例按向量库实际收录结果过滤。
切片映射表与索引版本表是 MySQL 和 Milvus 之间的显式桥梁。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.port.documents import DocumentRepository

DOCUMENT_COLUMNS = (
    "doc_id",
    "filename",
    "title",
    "authors",
    "publish_year",
    "abstract",
    "doi",
    "content_hash",
    "size_bytes",
    "uploaded_by",
    "chunks",
    "index_version",
    "status",
)

# 列表接口不需要摘要与内容哈希：少读两列大字段，也少传两段无用的 JSON。
LIST_COLUMNS = (
    "doc_id",
    "filename",
    "title",
    "authors",
    "publish_year",
    "size_bytes",
    "chunks",
    "index_version",
    "uploaded_by",
    "status",
    "created_at",
    "updated_at",
)


def _list_item(row: dict) -> dict:
    return {
        "filename": row["filename"],
        "doc_id": row.get("doc_id") or "",
        "title": row.get("title") or Path(row["filename"]).stem,
        "authors": row.get("authors") or "",
        "publish_year": int(row.get("publish_year") or 0),
        "size_bytes": int(row.get("size_bytes") or 0),
        "chunks": int(row.get("chunks") or 0),
        "index_version": row.get("index_version") or "",
        "uploaded_by": row.get("uploaded_by") or "",
        "status": row.get("status") or "active",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _id_filter(doc_ids: set[str] | None) -> tuple[str, list[str]]:
    """把向量库命中的 doc_id 下推到 SQL，分页前就滤掉未入库的文献。"""
    if doc_ids is None:
        return "", []
    ids = [str(value) for value in doc_ids if value]
    if not ids:
        return " AND 1 = 0", []
    placeholders = ", ".join(["%s"] * len(ids))
    return f" AND doc_id IN ({placeholders})", ids


class MySQLDocumentRepository(DocumentRepository):
    TABLE = "management_documents"
    CHUNK_TABLE = "management_document_chunks"
    VERSION_TABLE = "management_index_versions"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def list(self) -> list[dict]:
        """兼容无需分页的调用方（如重建元数据）；列表接口改用 list_paginated。"""
        columns = ", ".join(f"`{column}`" for column in DOCUMENT_COLUMNS + ("created_at", "updated_at"))
        rows = self._mysql.query(
            f"SELECT {columns} FROM `{self.TABLE}` "
            "WHERE status = 'active' ORDER BY filename ASC"
        )
        return [
            {
                **_list_item(row),
                "abstract": row.get("abstract") or "",
                "doi": row.get("doi") or "",
                "content_hash": row.get("content_hash") or "",
            }
            for row in rows
        ]

    def count(self, doc_ids: set[str] | None = None) -> int:
        clause, params = _id_filter(doc_ids)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` WHERE status = 'active'{clause}",
            tuple(params),
        )
        return int((row or {}).get("total", 0) or 0)

    def list_paginated(
        self, offset: int = 0, limit: int = 20, doc_ids: set[str] | None = None
    ) -> list[dict]:
        """服务端分页；显式列 + status/filename 索引，避免在内存里切全表。"""
        clause, params = _id_filter(doc_ids)
        columns = ", ".join(f"`{column}`" for column in LIST_COLUMNS)
        rows = self._mysql.query(
            f"SELECT {columns} FROM `{self.TABLE}` "
            f"WHERE status = 'active'{clause} ORDER BY filename ASC LIMIT %s OFFSET %s",
            (*params, max(1, min(int(limit), 200)), max(0, int(offset))),
        )
        return [_list_item(row) for row in rows]

    def get(self, filename: str) -> dict | None:
        row = self._mysql.query_one(
            f"SELECT * FROM `{self.TABLE}` WHERE filename = %s", (filename,)
        )
        return row

    def get_by_doc_id(self, doc_id: str) -> dict | None:
        row = self._mysql.query_one(
            f"SELECT * FROM `{self.TABLE}` WHERE doc_id = %s", (doc_id,)
        )
        return row

    @staticmethod
    def _metadata_where(
        title: str,
        author: str,
        year_from: int | None,
        year_to: int | None,
        doc_ids: set[str] | None,
    ) -> tuple[str, list]:
        clauses = ["status = 'active'"]
        params: list = []
        if title:
            clauses.append("(title LIKE %s OR filename LIKE %s)")
            params.extend((f"%{title}%", f"%{title}%"))
        if author:
            clauses.append("authors LIKE %s")
            params.append(f"%{author}%")
        if year_from is not None:
            clauses.append("publish_year >= %s")
            params.append(int(year_from))
        if year_to is not None:
            clauses.append("publish_year <= %s")
            params.append(int(year_to))
        id_clause, id_params = _id_filter(doc_ids)
        if id_clause:
            clauses.append(id_clause.removeprefix(" AND "))
            params.extend(id_params)
        return " AND ".join(clauses), params

    def count_by_metadata(
        self,
        *,
        title: str = "",
        author: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        doc_ids: set[str] | None = None,
    ) -> int:
        where, params = self._metadata_where(title, author, year_from, year_to, doc_ids)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` WHERE {where}", tuple(params)
        )
        return int((row or {}).get("total", 0) or 0)

    def query_by_metadata(
        self,
        *,
        title: str = "",
        author: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 100,
        offset: int = 0,
        doc_ids: set[str] | None = None,
    ) -> list[dict]:
        where, params = self._metadata_where(title, author, year_from, year_to, doc_ids)
        columns = ", ".join(f"`{column}`" for column in LIST_COLUMNS)
        rows = self._mysql.query(
            f"SELECT {columns} FROM `{self.TABLE}` WHERE {where} "
            "ORDER BY publish_year DESC, filename ASC LIMIT %s OFFSET %s",
            (*params, max(1, min(int(limit), 200)), max(0, int(offset))),
        )
        return [_list_item(row) for row in rows]

    def upsert(
        self,
        filename: str,
        size_bytes: int,
        chunks: int,
        index_version: str,
        *,
        metadata: dict | None = None,
    ) -> None:
        item = {
            "filename": filename,
            "size_bytes": size_bytes,
            "chunks": chunks,
            "index_version": index_version,
        }
        item.update(metadata or {})
        self.upsert_many([item])

    def upsert_many(self, items: list[dict]) -> None:
        if not items:
            return
        now = datetime.now()
        columns = list(DOCUMENT_COLUMNS) + ["created_at", "updated_at"]
        one_row = "(" + ", ".join(["%s"] * len(columns)) + ")"
        values_sql = ", ".join([one_row] * len(items))
        updates = ", ".join(
            f"`{column}` = VALUES(`{column}`)"
            for column in DOCUMENT_COLUMNS
            if column != "filename"
        )

        params: list = []
        for item in items:
            record = {
                "doc_id": "",
                "filename": "",
                "title": "",
                "authors": "",
                "publish_year": 0,
                "abstract": "",
                "doi": "",
                "content_hash": "",
                "size_bytes": 0,
                "uploaded_by": "admin",
                "chunks": 0,
                "index_version": "",
                "status": "active",
            }
            record.update({key: value for key, value in item.items() if key in DOCUMENT_COLUMNS})
            record["filename"] = item.get("filename") or ""
            params.extend(
                [record[column] for column in DOCUMENT_COLUMNS]
                + [item.get("created_at") or now, now]
            )

        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` ({', '.join(f'`{column}`' for column in columns)}) "
            f"VALUES {values_sql} ON DUPLICATE KEY UPDATE {updates}, `updated_at` = VALUES(`updated_at`)",
            tuple(params),
        )

    def delete(self, filename: str) -> None:
        self._mysql.execute(f"DELETE FROM `{self.TABLE}` WHERE filename = %s", (filename,))

    def sync_index(self, info: dict) -> None:
        """一次重建的结果整体落库，保证三份数据指向同一版本。

        先写元数据/版本，最后原子替换切片映射；任一步失败由各自的数据库事务回滚。
        """
        document_rows = info.get("document_rows")
        if document_rows is None:
            document_rows = [
                {
                    "filename": item["filename"],
                    "size_bytes": item.get("size_bytes", 0),
                    "chunks": info["chunks"],
                    "index_version": info["version"],
                }
                for item in self.list()
            ]
        document_rows = [dict(row) for row in document_rows]
        for row in document_rows:
            row.setdefault("index_version", info["version"])
            row.setdefault("status", "active")
        self.upsert_many(document_rows)
        filenames = [str(row.get("filename") or "") for row in document_rows if row.get("filename")]
        if filenames:
            placeholders = ", ".join(["%s"] * len(filenames))
            self._mysql.execute(
                f"DELETE FROM `{self.TABLE}` WHERE filename NOT IN ({placeholders})",
                tuple(filenames),
            )
        else:
            self._mysql.execute(f"DELETE FROM `{self.TABLE}`")
        self.save_index_version(info.get("index_version_row") or {"version": info["version"]})
        self.replace_chunks(info["version"], info.get("chunk_rows") or [])

    def replace_chunks(self, index_version: str, rows: list[dict]) -> None:
        """全量替换切片映射：与 Milvus 的 drop + rebuild 策略保持一致。"""
        now = datetime.now()
        columns = (
            "chunk_id", "doc_id", "filename", "chunk_seq",
            "page", "text_hash", "index_version", "created_at",
        )
        with self._mysql.transaction() as cursor:
            cursor.execute(f"DELETE FROM `{self.CHUNK_TABLE}`")
            if not rows:
                return
            one_row = "(" + ", ".join(["%s"] * len(columns)) + ")"
            values_sql = ", ".join([one_row] * len(rows))
            params: list = []
            for row in rows:
                params.extend(
                    (
                        row["chunk_id"],
                        row.get("doc_id", ""),
                        row.get("filename", ""),
                        int(row.get("chunk_seq", 0)),
                        int(row.get("page", 0)),
                        row.get("text_hash", ""),
                        index_version,
                        now,
                    )
                )
            cursor.execute(
                f"INSERT INTO `{self.CHUNK_TABLE}` "
                f"({', '.join(f'`{column}`' for column in columns)}) VALUES {values_sql}",
                tuple(params),
            )

    def save_index_version(self, record: dict) -> None:
        """写入新版本并把旧版本置为非生效，两步同事务。"""
        now = datetime.now()
        version = record.get("version") or ""
        with self._mysql.transaction() as cursor:
            cursor.execute(f"UPDATE `{self.VERSION_TABLE}` SET `is_active` = 0 WHERE `is_active` = 1")
            cursor.execute(
                f"INSERT INTO `{self.VERSION_TABLE}` "
                "(version, embedding_model, chunk_size, chunk_overlap, total_chunks, "
                "total_documents, schema_fingerprint, is_active, built_at, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s) "
                "ON DUPLICATE KEY UPDATE embedding_model = VALUES(embedding_model), "
                "chunk_size = VALUES(chunk_size), chunk_overlap = VALUES(chunk_overlap), "
                "total_chunks = VALUES(total_chunks), total_documents = VALUES(total_documents), "
                "schema_fingerprint = VALUES(schema_fingerprint), is_active = 1, "
                "built_at = VALUES(built_at)",
                (
                    version,
                    record.get("embedding_model", ""),
                    int(record.get("chunk_size", 0)),
                    int(record.get("chunk_overlap", 0)),
                    int(record.get("total_chunks", 0)),
                    int(record.get("total_documents", 0)),
                    record.get("schema_fingerprint", ""),
                    record.get("built_at", ""),
                    now,
                ),
            )
