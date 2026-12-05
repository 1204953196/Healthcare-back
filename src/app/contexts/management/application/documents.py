"""文献管理用例：列表、上传、删除、同步重建索引。

PDF 可以放在 docs/，也可以由 LITERATURE_SOURCE_DIR 指向外部目录；MySQL 只存
文献名称等元数据，正文切片只存 Milvus。管理端列表只展示向量库里真实存在的文献，
任何文件变化都同步重建 Milvus + manifest，然后清缓存并刷新缓存命名空间。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from app.config import get_settings, resolve_project_path
from app.contexts.consultation.infrastructure.pdf_loader import clean_source_name
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.documents import DocumentIndexer, DocumentRepository
from app.shared.errors import (
    ChunkNotFoundError,
    DocumentNotFoundError,
    IndexRebuildError,
    InvalidDocumentError,
)

logger = logging.getLogger(__name__)

DOCS_DIR = resolve_project_path(get_settings().rag.source_dir)
MAX_BYTES = 20 * 1024 * 1024


def _safe_name(filename: str) -> str:
    """去掉路径成分，避免上传时写到 docs/ 之外（需求 13.1）。"""
    name = Path(filename).name.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", ".."):
        raise InvalidDocumentError()
    return name


def _only_indexed(rows: list[dict], indexer: DocumentIndexer | None) -> list[dict]:
    """只保留向量库里真实存在的文献，避免 MySQL 名称与检索内容对不上。"""
    if indexer is None:
        return rows
    indexed = indexer.indexed_documents()
    return [
        row for row in rows
        if clean_source_name(Path(row.get("filename") or "").stem) in indexed
    ]


def _indexed_ids(indexer: DocumentIndexer | None) -> set[str] | None:
    """取向量库 doc_id；索引器没有该能力时返回 None，由调用方退回按名称过滤。"""
    if indexer is None:
        return None
    getter = getattr(indexer, "indexed_document_ids", None)
    if getter is None:
        return None
    try:
        return {str(value) for value in getter() if value}
    except Exception:
        logger.warning("读取向量库文献标识失败，改用文献名校验", exc_info=True)
        return None


def _page_args(offset: int, limit: int) -> tuple[int, int]:
    return max(0, int(offset)), max(1, min(int(limit), 200))


class ListDocuments:
    def __init__(
        self, repository: DocumentRepository, indexer: DocumentIndexer | None = None
    ) -> None:
        self._repository = repository
        self._indexer = indexer

    def execute(self, offset: int = 0, limit: int = 20) -> dict:
        """返回当前页与总数；仓储支持分页时过滤、计数、取页都在 MySQL 完成。"""
        offset, limit = _page_args(offset, limit)
        paginate = getattr(self._repository, "list_paginated", None)
        counter = getattr(self._repository, "count", None)
        ids = _indexed_ids(self._indexer)
        if paginate is not None and counter is not None and ids is not None:
            return {
                "total": int(counter(doc_ids=ids)),
                "items": list(paginate(offset=offset, limit=limit, doc_ids=ids)),
            }
        # 测试替身 / 老仓储：保持原有全量过滤语义，再在内存里切页。
        rows = _only_indexed(self._repository.list(), self._indexer)
        return {"total": len(rows), "items": rows[offset:offset + limit]}


class QueryDocuments:
    """按标题/作者/年份查询文献元数据。仓储没实现 SQL 查询时退化为内存过滤。"""

    def __init__(
        self, repository: DocumentRepository, indexer: DocumentIndexer | None = None
    ) -> None:
        self._repository = repository
        self._indexer = indexer

    def execute(
        self,
        *,
        title: str = "",
        author: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        """元数据查询同样走服务端分页，返回与列表接口一致的 {total, items}。"""
        offset, limit = _page_args(offset, limit)
        query = getattr(self._repository, "query_by_metadata", None)
        counter = getattr(self._repository, "count_by_metadata", None)
        ids = _indexed_ids(self._indexer)
        filters = {
            "title": title,
            "author": author,
            "year_from": year_from,
            "year_to": year_to,
        }
        if query is not None and counter is not None and ids is not None:
            total = int(counter(**filters, doc_ids=ids))
            rows = query(**filters, limit=limit, offset=offset, doc_ids=ids)
            return {"total": total, "items": list(rows)}

        keyword = title.strip().lower()
        writer = author.strip().lower()
        rows = [
            row
            for row in self._repository.list()
            if (not keyword or keyword in (row.get("title") or "").lower()
                or keyword in (row.get("filename") or "").lower())
            and (not writer or writer in (row.get("authors") or "").lower())
            and (year_from is None or int(row.get("publish_year") or 0) >= year_from)
            and (year_to is None or int(row.get("publish_year") or 0) <= year_to)
        ]
        matched = _only_indexed(rows, self._indexer)
        return {"total": len(matched), "items": matched[offset:offset + limit]}


class UploadDocument:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, filename: str, content: bytes, operator: str = "admin") -> dict:
        name = _safe_name(filename)
        if not name.lower().endswith(".pdf") or not content or len(content) > MAX_BYTES:
            raise InvalidDocumentError()

        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        path = DOCS_DIR / name
        existed = path.exists()
        previous = path.read_bytes() if existed else None
        path.write_bytes(content)
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            # 索引没建成就回滚文件，避免出现「文件变了但检索不到」的半状态
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(previous)
            logger.exception("上传文献后重建索引失败：%s", name)
            raise IndexRebuildError(detail=str(exc)) from exc

        sync = getattr(self._repository, "sync_index", None)
        if sync is not None:
            sync(info)
        else:
            self._repository.upsert(name, len(content), info["chunks"], info["version"])
        self._on_index_rebuilt(info["version"])
        self._audit.append(
            "document.upload", "document", name,
            {"size_bytes": len(content), "index_version": info["version"], "replaced": existed},
            operator,
        )
        return {"filename": name, "size_bytes": len(content), **info}


class DeleteDocument:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, filename: str, operator: str = "admin") -> None:
        name = _safe_name(filename)
        path = DOCS_DIR / name

        # 文件已经不在、但元数据/索引还留着：这是「上一次删除没走完」的残留。
        # 典型场景是删到一半进程重启（开发态 --reload、崩溃），unlink 成功但
        # repository.delete 没执行——此时文件没了、列表还在，再点删除只会拿到
        # 404，这条记录就永远删不掉。用户看到的就是「删了还在」。
        # 所以只要元数据还在，就允许把残留清掉，而不是要求文件必须存在。
        record = self._repository.get(name)
        exists = path.exists()
        if not exists and record is None:
            raise DocumentNotFoundError()

        remaining = list(DOCS_DIR.glob("*.pdf"))
        if exists and len(remaining) <= 1:
            raise InvalidDocumentError(
                user_message="至少需要保留一篇文献，如需清空请先在服务器停止文献检索能力。"
            )

        # 文件已消失时没有内容可回滚，重建失败的语义也随之变化：
        # 此时不能谎称「文件已恢复」，如实报索引重建失败即可。
        content = path.read_bytes() if exists else None
        if content is not None:
            path.unlink()
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            if content is not None:
                path.write_bytes(content)
            logger.exception("删除文献后重建索引失败：%s", name)
            raise IndexRebuildError(detail=str(exc)) from exc

        self._repository.delete(name)
        sync = getattr(self._repository, "sync_index", None)
        if sync is not None:
            sync(info)
        self._on_index_rebuilt(info["version"])
        self._audit.append(
            "document.delete", "document", name,
            {"index_version": info["version"], "file_present": exists},
            operator,
        )


class ListDocumentChunks:
    """文献切片列表与详情：正文来自向量库，归属信息来自文献元数据表。"""

    def __init__(
        self, repository: DocumentRepository, indexer: DocumentIndexer | None = None
    ) -> None:
        self._repository = repository
        self._indexer = indexer

    def _document(self, doc_id: str) -> dict:
        lookup = getattr(self._repository, "get_by_doc_id", None)
        row = lookup(doc_id) if lookup is not None else None
        if row is None:
            row = next(
                (item for item in self._repository.list() if item.get("doc_id") == doc_id),
                None,
            )
        if row is None:
            raise DocumentNotFoundError()
        return row

    def _chunks(self, doc_id: str) -> list[dict]:
        reader = getattr(self._indexer, "list_chunks", None) if self._indexer else None
        return list(reader(doc_id)) if reader is not None else []

    @staticmethod
    def _brief(document: dict, chunk_count: int) -> dict:
        return {
            "doc_id": str(document.get("doc_id") or ""),
            "filename": str(document.get("filename") or ""),
            "title": str(document.get("title") or Path(str(document.get("filename") or "")).stem),
            "index_version": str(document.get("index_version") or ""),
            "chunks": chunk_count,
        }

    @staticmethod
    def _item(chunk: dict, document: dict, total: int) -> dict:
        return {
            "chunk_id": chunk.get("chunk_id", ""),
            "doc_id": chunk.get("doc_id") or document.get("doc_id") or "",
            "doc_title": chunk.get("doc_title") or document.get("title") or "",
            "filename": str(document.get("filename") or ""),
            "page": int(chunk.get("page") or 0),
            "chunk_seq": int(chunk.get("chunk_seq") or 0),
            "chunk_index": int(chunk.get("chunk_seq") or 0) + 1,
            "total_chunks": total,
            "text": str(chunk.get("text") or ""),
            "text_length": len(str(chunk.get("text") or "")),
        }

    def execute(
        self,
        doc_id: str,
        *,
        keyword: str = "",
        page_filter: int | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        document = self._document(doc_id)
        chunks = self._chunks(doc_id)
        needle = str(keyword or "").strip().lower()
        matched = [
            chunk
            for chunk in chunks
            if (not needle
                or needle in chunk.get("text", "").lower()
                or needle in chunk.get("chunk_id", "").lower()
                or needle in str(chunk.get("page", "")))
            and (page_filter is None or int(chunk.get("page") or 0) == page_filter)
        ]
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        start = (page - 1) * page_size
        return {
            "document": self._brief(document, len(chunks)),
            "total": len(matched),
            "total_chunks": len(chunks),
            "page": page,
            "page_size": page_size,
            "items": [self._item(chunk, document, len(chunks)) for chunk in matched[start:start + page_size]],
        }

    def detail(self, doc_id: str, chunk_id: str) -> dict:
        document = self._document(doc_id)
        chunks = self._chunks(doc_id)
        position = next(
            (index for index, chunk in enumerate(chunks) if chunk.get("chunk_id") == chunk_id),
            None,
        )
        if position is None:
            raise ChunkNotFoundError()
        return {
            "document": self._brief(document, len(chunks)),
            "chunk": self._item(chunks[position], document, len(chunks)),
            "prev_chunk_id": chunks[position - 1]["chunk_id"] if position > 0 else "",
            "next_chunk_id": (
                chunks[position + 1]["chunk_id"] if position + 1 < len(chunks) else ""
            ),
        }


class RebuildDocumentIndex:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, operator: str = "admin") -> dict:
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            logger.exception("手动重建索引失败")
            raise IndexRebuildError(detail=str(exc)) from exc

        sync = getattr(self._repository, "sync_index", None)
        if sync is not None:
            sync(info)
        else:
            self._repository.upsert_many(
                [
                    {
                        "filename": item["filename"],
                        "size_bytes": item["size_bytes"],
                        "chunks": info["chunks"],
                        "index_version": info["version"],
                    }
                    for item in self._repository.list()
                ]
            )
        self._on_index_rebuilt(info["version"])
        self._audit.append("document.rebuild_index", "document", "", info, operator)
        return info
