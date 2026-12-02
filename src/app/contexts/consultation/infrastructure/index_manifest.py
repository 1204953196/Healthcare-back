"""索引清单（manifest）：让「这份索引」有身份。

RAG 系统里最难查的故障是「答案不对，但链路全绿」，而最常见的原因是
**索引和代码不同步**：换了切片参数、换了向量模型、加了几篇文献，
库里的向量还是上一套，检索自然召回不到该有的内容。

所以每次建索引都写一份清单，把「用什么模型、怎么切的、有多少块、哪些文档」
记下来，并算出一个版本指纹。这个指纹有三个用处：

    1. 缓存键带上它 → 换索引后旧答案自动失效（stale RAG 的第一道防线）
    2. 健康检查带上它 → 运维一眼看出线上跑的是哪一版知识
    3. 检索 trace 带上它 → 用户投诉「答错了」时，能确认当时用的是哪版索引

清单本身是纯 JSON，不依赖 Milvus，坏了也只是失去版本信息，不影响检索。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

UNKNOWN_VERSION = "unindexed"


@dataclass(frozen=True)
class IndexManifest:
    version: str
    embedding_model: str
    chunk_size: int
    chunk_overlap: int
    chunks: int
    documents: tuple[str, ...] = ()
    # 建索引时 docs/ 下的 PDF 文件名（含被去重跳过的那几个）。
    # documents 是清洗后的标题、去过重，拿来核对「目录变了没」不准，
    # 所以文件清单单独存一份。
    sources: tuple[str, ...] = ()
    built_at: str = ""
    extra: dict = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        *,
        embedding_model: str,
        chunk_size: int,
        chunk_overlap: int,
        chunks: int,
        documents: list[str],
        sources: list[str] | None = None,
        extra: dict | None = None,
    ) -> "IndexManifest":
        docs = tuple(sorted(set(documents)))
        payload = dict(extra or {})
        # 检索 schema / 双路权重也进指纹：换索引结构或换检索模式，旧缓存自动失效
        extra_basis = "|".join(f"{key}={payload[key]}" for key in sorted(payload))
        basis = "|".join(
            [embedding_model, str(chunk_size), str(chunk_overlap), str(chunks), *docs, extra_basis]
        )
        version = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]
        return cls(
            version=version,
            embedding_model=embedding_model,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            chunks=chunks,
            documents=docs,
            sources=tuple(sorted(set(sources or ()))),
            built_at=datetime.now().isoformat(timespec="seconds"),
            extra=payload,
        )

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "embedding_model": self.embedding_model,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            "chunks": self.chunks,
            "documents": list(self.documents),
            "sources": list(self.sources),
            "built_at": self.built_at,
            **self.extra,
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("索引清单已写入：%s（版本 %s）", path, self.version)

    @classmethod
    def load(cls, path: Path) -> "IndexManifest | None":
        """读不到就当没有——版本信息缺失不该让服务起不来。"""
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            known = {
                "version", "embedding_model", "chunk_size", "chunk_overlap",
                "chunks", "documents", "sources", "built_at",
            }
            return cls(
                version=data["version"],
                embedding_model=data.get("embedding_model", ""),
                chunk_size=int(data.get("chunk_size", 0)),
                chunk_overlap=int(data.get("chunk_overlap", 0)),
                chunks=int(data.get("chunks", 0)),
                documents=tuple(data.get("documents", [])),
                sources=tuple(data.get("sources", [])),
                built_at=data.get("built_at", ""),
                extra={key: value for key, value in data.items() if key not in known},
            )
        except (OSError, ValueError, KeyError):
            logger.warning("索引清单解析失败，按「无版本信息」处理：%s", path)
            return None
