"""离线建索引：把 docs/ 下的医学文献切片、向量化、写进 Milvus Lite。

用法：

    $env:PYTHONPATH = "src"
    python -m app.ingest

首次运行会下载向量模型：dev 配置用的是 models/bge-small-zh-v1.5（96M），
prod 若用 BAAI/bge-m3 则约 2G；下载走 HF_ENDPOINT 镜像，之后走本地缓存。
重建是幂等的：每次都会先删掉旧集合再写，避免重复片段越积越多。
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import PROJECT_ROOT, build_settings
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.milvus_literature import MilvusLiterature
from app.contexts.consultation.infrastructure.pdf_loader import load_chunks
from app.shared.logging import setup_logging

logger = logging.getLogger(__name__)

DOCS_DIR = PROJECT_ROOT / "docs"


def main() -> None:
    settings = build_settings()
    setup_logging(settings.log_level)

    logger.info("文献目录：%s", DOCS_DIR)
    chunks = load_chunks(Path(DOCS_DIR))
    if not chunks:
        logger.error("没有切出任何片段，检查 docs/ 下是否有 PDF")
        return

    literature = MilvusLiterature(settings.rag, EmbeddingModel(settings.rag.embedding_model))
    total = literature.rebuild(chunks)

    logger.info("索引构建完成：%s 个片段 → %s", total, settings.rag.milvus_uri)


if __name__ == "__main__":
    main()
