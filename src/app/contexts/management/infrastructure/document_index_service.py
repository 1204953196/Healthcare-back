"""文献索引重建服务。

同步执行（用户确认的方案）：docs/ 下文件变化后，按当前切片参数重建 Milvus，
写回 manifest 版本指纹，并把文献元数据、切片映射、版本记录一并交给 MySQL 仓储。
用例层随后清空进程内缓存并刷新缓存命名空间，
保证咨询侧不会继续拿到旧知识上的答案。

与 app.ingest 共用 load_chunks / MilvusRetriever / write_manifest，不重复实现。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path

from app.config import RagConfig, resolve_project_path
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.milvus_retriever import make_chunk_id, MilvusRetriever
from app.contexts.consultation.infrastructure.pdf_loader import (
    content_hash_for,
    doc_id_for,
    extract_metadata,
    load_chunks,
)
from app.contexts.management.domain.port.documents import DocumentIndexer

logger = logging.getLogger(__name__)


class DocumentIndexService(DocumentIndexer):
    def __init__(
        self,
        config: RagConfig,
        retriever: MilvusRetriever | None,
        indexed_docs_ttl_seconds: float = 120.0,
    ) -> None:
        self._config = config
        self._retriever = retriever
        self._source_dir = resolve_project_path(config.source_dir)
        self._ttl = max(0.0, float(indexed_docs_ttl_seconds))
        self._indexed_cache: tuple[set[str], set[str]] | None = None
        self._indexed_cache_version = ""
        self._indexed_cache_at = 0.0
        self._indexed_lock = threading.Lock()

    def rebuild(self) -> dict:
        if self._retriever is None:
            raise RuntimeError("文献检索能力未启用，无法重建索引")
        self.invalidate_indexed_cache()

        chunks = load_chunks(
            self._source_dir,
            chunk_size=self._config.chunk_size,
            chunk_overlap=self._config.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError(f"文献源目录下没有可切片的 PDF 文献：{self._source_dir}")

        total = self._retriever.rebuild(chunks)
        # 内容重复的 PDF 会被 load_chunks 跳过；只把真正进了向量库的文献写进 MySQL，
        # 管理端列表才不会列出「有名字却检索不到」的条目。
        indexed_ids = {chunk.doc_id for chunk in chunks}
        pdf_paths = [
            path for path in sorted(self._source_dir.glob("*.pdf"))
            if doc_id_for(path) in indexed_ids
        ]
        sources = [path.name for path in pdf_paths]
        manifest = self._retriever.write_manifest(chunks, sources=sources)

        document_rows = self._build_document_rows(pdf_paths, chunks)
        chunk_rows = self._build_chunk_rows(pdf_paths, chunks)
        index_version_row = {
            "version": manifest.version,
            "embedding_model": manifest.embedding_model,
            "chunk_size": manifest.chunk_size,
            "chunk_overlap": manifest.chunk_overlap,
            "total_chunks": manifest.chunks,
            "total_documents": len(sources),
            "schema_fingerprint": str(manifest.extra.get("schema", "")),
            "built_at": manifest.built_at,
        }

        logger.info("管理端重建索引完成：版本 %s，%s 块", manifest.version, total)
        return {
            "version": manifest.version,
            "chunks": total,
            "documents": len(sources),
            "built_at": manifest.built_at,
            "document_rows": document_rows,
            "chunk_rows": chunk_rows,
            "index_version_row": index_version_row,
        }

    @staticmethod
    def _build_document_rows(pdf_paths: list[Path], chunks: list) -> list[dict]:
        chunks_by_doc: dict[str, int] = {}
        for chunk in chunks:
            chunks_by_doc[chunk.doc_id] = chunks_by_doc.get(chunk.doc_id, 0) + 1

        rows: list[dict] = []
        for path in pdf_paths:
            doc_id = doc_id_for(path)
            metadata = extract_metadata(path)
            rows.append(
                {
                    "doc_id": doc_id,
                    "filename": path.name,
                    "title": metadata["title"] or path.stem,
                    "authors": metadata["authors"],
                    "publish_year": metadata["publish_year"],
                    "abstract": metadata["abstract"],
                    "doi": metadata["doi"],
                    "content_hash": content_hash_for(path),
                    "size_bytes": path.stat().st_size,
                    "chunks": chunks_by_doc.get(doc_id, 0),
                }
            )
        return rows

    @staticmethod
    def _build_chunk_rows(pdf_paths: list[Path], chunks: list) -> list[dict]:
        filename_by_doc = {doc_id_for(path): path.name for path in pdf_paths}
        return [
            {
                "chunk_id": make_chunk_id(chunk.doc_id or chunk.source, chunk.seq),
                "doc_id": chunk.doc_id,
                "filename": filename_by_doc.get(chunk.doc_id, ""),
                "chunk_seq": int(chunk.seq),
                "page": int(chunk.page),
                "text_hash": hashlib.sha256(chunk.text.encode("utf-8")).hexdigest(),
            }
            for chunk in chunks
        ]

    def _indexed(self) -> tuple[set[str], set[str]]:
        """(doc_ids, doc_titles) 的进程内缓存。

        列表页每次翻页都要拿这份清单；索引版本变化时自动失效，重建索引另行主动失效。
        """
        if self._retriever is None:
            return set(), set()
        version = self._retriever.index_version
        now = time.monotonic()
        cached = self._indexed_cache
        if (
            cached is not None
            and self._indexed_cache_version == version
            and now < self._indexed_cache_at
        ):
            return cached
        with self._indexed_lock:
            now = time.monotonic()
            cached = self._indexed_cache
            if (
                cached is not None
                and self._indexed_cache_version == version
                and now < self._indexed_cache_at
            ):
                return cached
            try:
                loader = getattr(self._retriever, "indexed_entities", None)
                entities = loader() if loader else (set(), self._retriever.indexed_documents())
            except Exception:
                logger.exception("查询向量库文献清单失败，管理端暂时不展示文献")
                return set(), set()
            self._indexed_cache = entities
            self._indexed_cache_version = version
            self._indexed_cache_at = time.monotonic() + self._ttl
            return entities

    def indexed_documents(self) -> set[str]:
        """向量库里真实存在的文献名（不含扩展名），用于校验管理端列表。"""
        return self._indexed()[1]

    def indexed_document_ids(self) -> set[str]:
        """向量库里真实存在的文献标识，供 MySQL 在分页前过滤。"""
        return self._indexed()[0]

    def invalidate_indexed_cache(self) -> None:
        with self._indexed_lock:
            self._indexed_cache = None
            self._indexed_cache_version = ""
            self._indexed_cache_at = 0.0

    def list_chunks(self, doc_id: str) -> list[dict]:
        """读取单篇文献的切片正文；检索器不可用时返回空列表。"""
        if self._retriever is None:
            return []
        try:
            return self._retriever.list_chunks(doc_id)
        except Exception:
            logger.exception("读取文献切片失败：%s", doc_id)
            return []

    def describe(self) -> dict:
        if self._retriever is None:
            return {
                "version": "unindexed",
                "chunks": 0,
                "documents": 0,
                "retrieval_mode": "dense",
                "schema": "unknown",
            }
        return self._retriever.describe()
