"""医学文献检索（Milvus Lite + BGE 向量模型）。

Milvus Lite 是嵌入式实现，索引就是一个本地 .db 文件，不需要单独起服务。

检索流程：问题 → 向量化 → 余弦相似度 Top-K → 拼成带出处的依据。
搜不到、索引没建、模型没加载，一律返回空列表或抛异常由用例层降级，
绝不让「文献挂了」影响问答本身（需求 12.2）。

两道相关性门槛，缺一不可：
    min_score     绝对下限。中文文本的余弦相似度普遍偏高，无关片段也能到 0.45，
                  所以这个值只能实测标定，配在 rag.min_score 里。
    score_margin  相对下限。比本轮最高分低出太多的片段直接丢，
                  避免「凑够 top_k 条」把低分结果也拉进来。
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import PROJECT_ROOT, RagConfig
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.pdf_loader import TextChunk

logger = logging.getLogger(__name__)

# 入库时每批写多少条
INSERT_BATCH = 256


class MilvusLiterature:
    """LiteraturePort 的实现。"""

    name = "医学文献(Milvus)"

    def __init__(self, config: RagConfig, embedding: EmbeddingModel) -> None:
        self._config = config
        self._embedding = embedding
        self._client = None
        self._loaded = False

    # ------------------------------------------------------------------ 探活
    def check(self) -> DependencyStatus:
        try:
            if not self._client_instance().has_collection(self._config.collection):
                return DependencyStatus(self.name, False, "索引尚未构建，可运行 python -m app.ingest")
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("文献库探活失败：%s", exc)
            return DependencyStatus(self.name, False, f"不可用：{type(exc).__name__}")

    # ------------------------------------------------------------------ 检索
    def search(self, question: Question, min_score: float | None = None) -> list[Evidence]:
        if not self._client_instance().has_collection(self._config.collection):
            logger.info("文献索引不存在，跳过检索")
            return []

        self._ensure_loaded()
        vector = self._embedding.encode_one(question.text)
        results = self._client_instance().search(
            collection_name=self._config.collection,
            data=[vector],
            limit=self._config.top_k,
            output_fields=["text", "source", "page"],
        )

        hits = results[0] if results else []
        if not hits:
            return []

        scores = [float(hit.get("distance") or 0) for hit in hits]
        # 本轮的最高分。低于它的 margin 之外的片段，就算过了绝对下限也不收。
        # 调用方传了 min_score 就用更严的那个（混合作答时图谱已答主体，文献宁缺勿滥）。
        absolute = self._config.min_score if min_score is None else min_score
        floor = max(absolute, max(scores) - self._config.score_margin)

        evidences: list[Evidence] = []
        for hit in hits:
            score = float(hit.get("distance") or 0)
            if score < floor:
                continue

            entity = hit.get("entity", {})
            source = entity.get("source", "未知来源")
            page = entity.get("page", 0)
            evidences.append(
                Evidence(
                    kind=EvidenceKind.LITERATURE,
                    title=f"{source}（第 {page} 页）",
                    summary=(entity.get("text") or "").strip(),
                    source=source,
                )
            )

        logger.info(
            "文献检索命中 %s 条（最高分 %.3f，门槛 %.3f，问题：%s）",
            len(evidences),
            max(scores),
            floor,
            question.text,
        )
        return evidences

    # ------------------------------------------------------------------ 建库
    def rebuild(self, chunks: list[TextChunk]) -> int:
        """重建索引。返回入库条数。只在 ingest 脚本里调用。"""
        if not chunks:
            return 0

        client = self._client_instance()
        if client.has_collection(self._config.collection):
            client.drop_collection(self._config.collection)
        self._loaded = False  # 重建之后要重新 load

        client.create_collection(
            collection_name=self._config.collection,
            dimension=self._embedding.dimension,
            metric_type="COSINE",
            auto_id=True,
        )

        total = 0
        for batch_start in range(0, len(chunks), INSERT_BATCH):
            batch = chunks[batch_start : batch_start + INSERT_BATCH]
            vectors = self._embedding.encode([chunk.text for chunk in batch])
            rows = [
                {
                    "text": chunk.text,
                    "source": chunk.source,
                    "page": chunk.page,
                    "vector": vector,
                }
                for chunk, vector in zip(batch, vectors)
            ]
            client.insert(collection_name=self._config.collection, data=rows)
            total += len(rows)
            logger.info("已入库 %s/%s", total, len(chunks))

        return total

    # ------------------------------------------------------------------ 内部
    def _ensure_loaded(self) -> None:
        """Milvus 的集合要先 load 进内存才能检索，且每个进程只需做一次。"""
        if self._loaded:
            return
        self._client_instance().load_collection(self._config.collection)
        self._loaded = True

    def _client_instance(self):
        if self._client is None:
            from pymilvus import MilvusClient

            uri = self._resolve_uri()
            logger.debug("连接 Milvus Lite：%s", uri)
            self._client = MilvusClient(uri=str(uri))
        return self._client

    def _resolve_uri(self) -> Path:
        """相对路径按项目根目录解析，避免从别的目录启动时找不到索引。"""
        path = Path(self._config.milvus_uri)
        return path if path.is_absolute() else PROJECT_ROOT / path
