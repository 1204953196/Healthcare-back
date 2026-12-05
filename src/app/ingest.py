"""离线建索引：把 docs/ 下的医学文献切片、向量化、写进 Milvus Lite。

用法：

    $env:PYTHONPATH = "$PWD\src"
    python -m app.ingest

首次运行会下载向量模型：dev 配置用的是 models/bge-small-zh-v1.5（96M），
prod 若用 BAAI/bge-m3 则约 2G；下载走 HF_ENDPOINT 镜像，之后走本地缓存。

这一步是 RAG 的「知识库准备」，输出三样东西：
    1. 向量库里的块（带 doc:seq 稳定 id、文档名、页码）
       schema 为 dense 向量 + BM25 稀疏向量双字段，text 用 jieba 中文分词；
       稀疏字段由 Milvus 的 BM25 Function 自动生成，支持混合检索
    2. milvus_manifest.json（版本指纹：模型 + 切片参数 + 文档集合 + 检索 schema
       + 融合算法/权重/名额 + 切片清洗规则版本；换任一参数旧缓存自动失效）
    3. 控制台/日志里的一份体检报告（片段数、平均长度、去重率）

切片前会按 docs/文献切片清洗规则.md 做版面清洗：单栏/双栏重排、
去页眉页脚、截断参考文献、扫描页 OCR 回退。规则版本写进清单指纹，
**规则或切片参数变了都必须重建一次索引**。

重建是幂等的：每次先删旧集合再写，避免重复片段越积越多。
**升级到混合检索、或换过 BM25 分词器 / 融合参数后必须重建一次**：
旧集合没有 sparse 字段（或分词不对），服务会按 dense 单路降级或召回失真，
/health 会提示重新执行本命令。
注意：重建之后清单版本会变，进程内缓存里基于旧版本键的答案自然失效，
这是有意的——换了知识库却继续用老答案，比缓存穿透更危险。
"""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

from app.config import build_settings, resolve_project_path
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever
from app.contexts.consultation.infrastructure.pdf_loader import load_chunks
from app.shared.logging import setup_logging

logger = logging.getLogger(__name__)

def main() -> None:
    settings = build_settings()
    setup_logging(settings.log_level)
    rag = settings.rag
    docs_dir = resolve_project_path(rag.source_dir)

    logger.info("文献目录：%s", docs_dir)
    pdf_files = sorted(docs_dir.glob("*.pdf"))
    chunks = load_chunks(
        docs_dir,
        chunk_size=rag.chunk_size,
        chunk_overlap=rag.chunk_overlap,
    )
    if not chunks:
        logger.error("没有切出任何片段，检查文献源目录下是否有 PDF：%s", docs_dir)
        return

    _report(chunks)

    retriever = MilvusRetriever(rag, EmbeddingModel(rag.embedding_model))
    total = retriever.rebuild(chunks)
    # 文件清单按「目录里实际有几个 PDF」记，不是按切片用了几篇：
    # 去重跳过的重复文件也要记上，否则健康检查会天天提示「有文献未入库」
    manifest = retriever.write_manifest(chunks, sources=[path.name for path in pdf_files])

    logger.info(
        "索引构建完成：%s 个片段 → %s（版本 %s，模型 %s）",
        total,
        rag.milvus_uri,
        manifest.version,
        manifest.embedding_model,
    )


def _report(chunks) -> None:
    """建库体检。这些数字比「建成功了」有用得多：

    片段太少 → 语料没解析出来；平均长度过短 → 切片切碎了；
    单篇占比过高 → 检索会被一篇文档霸屏（组装阶段虽然有 per-doc 限额，
    但源头失衡仍然说明语料有问题）。
    """
    lengths = [len(chunk.text) for chunk in chunks]
    per_doc = Counter(chunk.source for chunk in chunks)
    duplicates = len(chunks) - len({chunk.text[:120] for chunk in chunks})

    logger.info(
        "切片体检：%s 篇 / %s 块，平均 %s 字（最短 %s，最长 %s），重复 %s 块",
        len(per_doc),
        len(chunks),
        sum(lengths) // len(lengths),
        min(lengths),
        max(lengths),
        duplicates,
    )
    top = per_doc.most_common(1)
    if top and top[0][1] / len(chunks) > 0.4:
        logger.warning("单篇文献占比过高（%s 块，%.0f%%），检索易被它霸屏：%s",
                       top[0][1], 100 * top[0][1] / len(chunks), top[0][0])


if __name__ == "__main__":
    main()
