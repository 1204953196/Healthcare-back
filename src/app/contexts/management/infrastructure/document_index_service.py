"""文献索引重建服务。

同步执行（用户确认的方案）：docs/ 下文件变化后，按当前切片参数重建 Milvus，
写回 manifest 版本指纹。用例层随后清空进程内缓存并刷新缓存命名空间，
保证咨询侧不会继续拿到旧知识上的答案。

与 app.ingest 共用 load_chunks / MilvusRetriever / write_manifest，不重复实现。
"""
from __future__ import annotations

import logging
from pathlib import Path

from app.config import PROJECT_ROOT, RagConfig
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever
from app.contexts.consultation.infrastructure.pdf_loader import load_chunks
from app.contexts.management.domain.port.documents import DocumentIndexer

logger = logging.getLogger(__name__)

DOCS_DIR = PROJECT_ROOT / "docs"


class DocumentIndexService(DocumentIndexer):
    def __init__(self, config: RagConfig, retriever: MilvusRetriever | None) -> None:
        self._config = config
        self._retriever = retriever

    def rebuild(self) -> dict:
        if self._retriever is None:
            raise RuntimeError("文献检索能力未启用，无法重建索引")

        chunks = load_chunks(
            DOCS_DIR,
            chunk_size=self._config.chunk_size,
            chunk_overlap=self._config.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("docs/ 下没有可切片的 PDF 文献")

        total = self._retriever.rebuild(chunks)
        sources = [path.name for path in sorted(DOCS_DIR.glob("*.pdf"))]
        manifest = self._retriever.write_manifest(chunks, sources=sources)
        logger.info("管理端重建索引完成：版本 %s，%s 块", manifest.version, total)
        return {
            "version": manifest.version,
            "chunks": total,
            "documents": len(sources),
            "built_at": manifest.built_at,
        }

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
