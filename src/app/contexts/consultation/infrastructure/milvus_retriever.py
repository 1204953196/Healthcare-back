"""医学文献混合检索适配器（Milvus Lite：dense 向量 + BM25 稀疏向量）。

这一层是 RAG 的 R 落地处，也是「PDF 文献内容与 Neo4j 图谱共同作答」的入口：
docs/*.pdf 经 app.ingest 切片、向量化后写入这里；每次提问都从本检索器召回
文献块，与图谱事实一起进入 ContextAssembler，最终由生成阶段统一消费。

检索采用**双路混合**（与 03_大健康项目开发指导.doc 的 RETRIEVAL_MODE=hybrid 一致）：

    dense  向量语义路：BGE 句向量 + COSINE，擅长「意思相近但用词不同」
    sparse BM25 关键词路：Milvus 内置 BM25 Function 把 text 编成稀疏向量，
                          擅长药名、检查名、编号这类必须字面对上的专有词
    融合  默认 RRF（倒数排名融合）：Σ w/(k + rank)，不受两路分数量纲影响；
          也可配 weighted 走两路 min-max 加权求和。最终 top_k 里给 BM25 独有命中
          预留 sparse_reserve 个「稀疏名额」，避免它们被 dense 余弦门槛整体挡掉。

四点刻意的设计：

1. **门槛仍只看 dense 余弦分**（min_score / mixed_min_score 是照余弦标定的）。
   融合分只决定排序，避免换检索模式就得整套重标阈值。BM25 独有命中会在
   稀疏检索时顺带取回 vector 字段，现算余弦。
2. **余弦相似度低于 60% 的资料一律不进答案**（MIN_COSINE_SIMILARITY 硬门槛）。
   这是业务规则，不能通过配置/环境变量调低。稀疏名额与相邻块扩展也得遵守：
   前者仍要过 60% 余弦下限，后者用自己的向量现算余弦，不能继承锚点分数蒙混过关。
3. **旧索引自动回退**。升级前建的集合没有 sparse 字段，检索时自动退回 dense
   单路并在 /health 里提示重建；BM25 查询失败同样回退，绝不因增强路故障中断问答。
4. **永不抛异常**。任何异常转成 trace.degraded / reason，上层决定降级话术。

另外保留：稳定块身份（chunk_id）、相邻块扩展、索引清单版本指纹、docs/ 漂移检查。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import replace
from pathlib import Path

from app.config import PROJECT_ROOT, RagConfig, get_settings, resolve_project_path
from app.contexts.consultation.domain.model.retrieval import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievedChunk,
)
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.index_manifest import IndexManifest, UNKNOWN_VERSION
from app.contexts.consultation.infrastructure.pdf_loader import TextChunk
from app.contexts.consultation.infrastructure.pdf_cleaner import CLEANING_VERSION

logger = logging.getLogger(__name__)

# 业务硬门槛：向量库里与问题余弦相似度低于 60% 的资料不进答案。
# 不随 min_score / sparse_min_score / 管理端配置变化，任何入选通道都要过这一关。
MIN_COSINE_SIMILARITY = 0.60

INSERT_BATCH = 256
OUTPUT_FIELDS = ["text", "doc_id", "doc_title", "page", "chunk_seq"]
# 稀疏检索额外取回向量：BM25 独有命中没有 cosine 分，用它现算，才能沿用门槛
SPARSE_OUTPUT_FIELDS = [*OUTPUT_FIELDS, "vector"]

DENSE_FIELD = "vector"
SPARSE_FIELD = "sparse"
TEXT_FIELD = "text"
BM25_FUNCTION = "text_bm25_fn"
# 写进索引清单的版本标记：schema 变了，指纹也跟着变，旧缓存自动失效
# v2：text 字段改用 jieba 中文分词。默认 standard analyzer 不切中文词，
#     「一氧化氮 / 心肌肥厚 / 降钙素基因相关肽」这类标题词在 2/3 的问题上
#     直接召回 0 条，稀疏路形同虚设。
HYBRID_SCHEMA = "hybrid-dense-bm25-jieba-v2"
# Milvus Lite 支持的中文 tokenizer（需安装 jieba）；standard 为中文不分词
BM25_ANALYZER = {"tokenizer": "jieba"}

# 语料目录。和 app.ingest 用的是同一个位置——索引「应该覆盖哪些文件」以它为准；
# 目录被移走时通过 LITERATURE_SOURCE_DIR 指向新位置，漂移检查也不会误报。
DOCS_DIR = resolve_project_path(get_settings().rag.source_dir)


class MilvusRetriever:
    """RetrieverPort 的实现：dense + BM25 sparse 混合检索。"""

    name = "医学文献(Milvus)"

    def __init__(self, config: RagConfig, embedding: EmbeddingModel) -> None:
        self._config = config
        self._embedding = embedding
        self._client = None
        self._loaded = False
        self._manifest: IndexManifest | None = None
        self._manifest_loaded = False
        # None = 还没探过集合 schema
        self._hybrid_capable: bool | None = None
        # 建库时实际用的 analyzer，写进清单版本指纹，便于 /health 说明
        self._analyzer: str = "standard"
        # 客户端 / 集合加载都可能被「预热线程」和「第一个真实请求」同时触发。
        # 用可重入锁：_ensure_loaded 内部会再调 _client_instance，同一线程要能重入。
        self._init_lock = threading.RLock()

    def warmup(self, attempts: int = 3) -> int:
        """预热：加载向量模型、装载集合、跑一次 dense + BM25 检索。

        为什么值得单独做：这些都藏在第一次检索的懒加载里。实测进程刚起来时
        第一个问题要等 10~18 秒（模型 7 秒 + jieba 分词器 1 秒 + 索引装载），
        和问题本身毫无关系，用户只会觉得「这个系统很慢」。启动后台跑一次，
        首问就回到正常的几百毫秒。

        Milvus Lite 是单进程独占的：开发态 `--reload` 重启时，旧进程可能还没
        释放数据目录锁，新进程这一次预热就会失败（表现为「首个问题慢一点」）。
        所以这里退避重试几次，把这类重启竞态吃掉。

        返回预热耗时（毫秒），失败返回负数。
        """
        started = time.perf_counter()
        for attempt in range(1, max(1, attempts) + 1):
            try:
                client = self._client_instance()
                if not client.has_collection(self._config.collection):
                    logger.info("向量索引尚未构建，跳过检索预热")
                    return 0
                self._ensure_loaded()
                # 真跑一次检索：既让模型跑完首帧，也让 Milvus 的 jieba 分词器初始化好
                vector = self._embedding.encode_one("预热")
                self._search_dense(client, vector, 1)
                if self._effective_mode(client) == "hybrid":
                    self._search_sparse(client, "预热", 1)
            except Exception as exc:
                if attempt >= attempts:
                    logger.warning(
                        "文献检索预热失败，首个问题会慢一些（不影响作答）：%s", exc
                    )
                    return -_elapsed_ms(started)
                logger.info(
                    "预热第 %s 次失败，%s 秒后重试（通常是重启时向量库锁还没释放）：%s",
                    attempt,
                    2 * attempt,
                    exc,
                )
                # 失败了要重连：客户端持有的是打不开的数据目录，不重建永远失败
                self._client = None
                self._loaded = False
                self._hybrid_capable = None
                time.sleep(2 * attempt)
                continue

            elapsed = _elapsed_ms(started)
            logger.info("文献检索预热完成：%sms", elapsed)
            return elapsed
        return -_elapsed_ms(started)

    def configure(self, *, top_k: int | None = None) -> None:
        """管理端修改 top_k 后立即调整召回截断数量。"""
        if top_k is not None:
            object.__setattr__(self._config, "top_k", max(1, int(top_k)))

    # ------------------------------------------------------------------ 元信息
    @property
    def index_version(self) -> str:
        manifest = self._load_manifest()
        return manifest.version if manifest else UNKNOWN_VERSION

    @property
    def configured_mode(self) -> str:
        """配置里的检索模式，只认 hybrid / dense。"""
        return "hybrid" if str(self._config.retrieval_mode).strip().lower() == "hybrid" else "dense"

    def indexed_entities(self) -> tuple[set[str], set[str]]:
        """一次查询同时取回已入库文献的 doc_id 与 doc_title。

        管理端列表按 doc_id 在 MySQL 里过滤、分页，避免先取回全表再在内存里筛。
        """
        client = self._client_instance()
        if not client.has_collection(self._config.collection):
            return set(), set()
        self._ensure_loaded()
        rows = client.query(
            collection_name=self._config.collection,
            filter="",
            output_fields=["doc_id", "doc_title"],
            limit=16384,
        )
        ids = {str(row["doc_id"]) for row in rows if row.get("doc_id")}
        names = {str(row["doc_title"]) for row in rows if row.get("doc_title")}
        return ids, names

    def indexed_documents(self) -> set[str]:
        """从向量库本身读出已入库的文献名（doc_title，即不含扩展名的文件名）。"""
        return self.indexed_entities()[1]

    def list_chunks(self, doc_id: str) -> list[dict]:
        """按文档标识取出全部切片正文，供管理端核对分段信息。

        单篇文献的切片量远小于全库，一次取出后按 chunk_seq 排序即可；
        查询失败按检索器惯例降级为空列表，不阻断管理端页面。
        """
        if not doc_id:
            return []
        try:
            client = self._client_instance()
            if not client.has_collection(self._config.collection):
                return []
            self._ensure_loaded()
            rows = client.query(
                collection_name=self._config.collection,
                filter=f"doc_id == {json.dumps(doc_id)}",
                output_fields=["id", "doc_id", "doc_title", "page", "chunk_seq", "text"],
                limit=16384,
            )
        except Exception:
            logger.warning("查询文献切片失败：%s", doc_id, exc_info=True)
            return []

        chunks = [
            {
                "chunk_id": str(row.get("id") or ""),
                "doc_id": str(row.get("doc_id") or doc_id),
                "doc_title": str(row.get("doc_title") or ""),
                "page": int(row.get("page") or 0),
                "chunk_seq": int(row.get("chunk_seq") or 0),
                "text": str(row.get("text") or ""),
            }
            for row in rows
        ]
        chunks.sort(key=lambda item: item["chunk_seq"])
        return chunks

    def describe(self) -> dict:
        """给健康检查 / 管理接口看的索引概况。"""
        manifest = self._load_manifest()
        if manifest is None:
            return {
                "version": UNKNOWN_VERSION,
                "chunks": 0,
                "documents": 0,
                "retrieval_mode": self.configured_mode,
                "schema": "unknown",
            }
        return {
            "version": manifest.version,
            "chunks": manifest.chunks,
            "documents": len(manifest.documents),
            "embedding_model": manifest.embedding_model,
            "built_at": manifest.built_at,
            "retrieval_mode": manifest.extra.get("retrieval_mode", self.configured_mode),
            "schema": manifest.extra.get("schema", "dense-v0"),
            "cleaning": manifest.extra.get("cleaning", "legacy"),
            "fusion": manifest.extra.get("fusion", self._config.fusion),
            "rrf_k": manifest.extra.get("rrf_k", self._config.rrf_k),
            "sparse_reserve": manifest.extra.get("sparse_reserve", self._config.sparse_reserve),
        }

    # ------------------------------------------------------------------ 探活
    def check(self) -> DependencyStatus:
        try:
            client = self._client_instance()
            if not client.has_collection(self._config.collection):
                return DependencyStatus(self.name, False, "索引尚未构建，可运行 python -m app.ingest")
            version = self.index_version
            if version == UNKNOWN_VERSION:
                # 集合在、清单不在：多半是升级前建的旧索引，字段可能对不上。
                # 仍然算健康（还能检索），但要把「该重建」说清楚
                return DependencyStatus(
                    self.name, True, "索引缺少版本清单（可能是旧版索引），建议重新执行 app.ingest"
                )

            hybrid = self._schema_has_sparse(client)
            if self.configured_mode == "hybrid" and not hybrid:
                detail = f"索引版本 {version}；旧 schema 缺 sparse 字段，当前按 dense 单路检索，请重新执行 python -m app.ingest"
            else:
                detail = f"索引版本 {version}；检索模式 {self.configured_mode}"
                if hybrid:
                    detail += "（dense + BM25 双路）"
            drift = self._document_drift()
            if drift:
                # 索引能用，但和 docs/ 对不上：能检索不代表能检索到你新放进去的那篇
                return DependencyStatus(self.name, True, f"{detail}；{drift}")
            return DependencyStatus(self.name, True, detail)
        except Exception as exc:
            logger.warning("文献库探活失败：%s", exc)
            return DependencyStatus(self.name, False, f"不可用：{type(exc).__name__}")

    def _document_drift(self) -> str:
        """比对「清单里记的文件」与「docs/ 下现在的文件」。

        这一项防的是最隐蔽的一种故障：往 docs/ 丢了一篇文献、忘了重新 ingest，
        问答照常跑、健康检查全绿，只是永远检索不到那篇新文献。
        索引仍然可用，所以只给提示、不判故障。
        """
        manifest = self._load_manifest()
        if manifest is None or not manifest.sources:
            return ""

        try:
            current = {path.name for path in DOCS_DIR.glob("*.pdf")}
        except OSError:
            return ""

        added = sorted(current - set(manifest.sources))
        removed = sorted(set(manifest.sources) - current)
        if not added and not removed:
            return ""

        parts: list[str] = []
        if added:
            parts.append(f"docs/ 有 {len(added)} 篇文献未入库（{_preview(added)}）")
        if removed:
            parts.append(f"{len(removed)} 篇已从 docs/ 移除但仍留在索引")
        return "，".join(parts) + "，请重新执行 python -m app.ingest"

    # ------------------------------------------------------------------ 检索
    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        started = time.perf_counter()
        version = self.index_version
        mode = self.configured_mode
        fallback_note = ""

        try:
            client = self._client_instance()
            if not client.has_collection(self._config.collection):
                return RetrievalResult(
                    trace=RetrievalTrace(
                        executed=False,
                        reason="索引尚未构建，可运行 python -m app.ingest",
                        index_version=version,
                        mode=mode,
                    )
                )

            self._ensure_loaded()
            vector = self._embedding.encode_one(query.text)

            # 旧索引 / 老版本 pymilvus 没有 sparse 字段时自动退回单路
            mode = self._effective_mode(client)
            dense_hits = self._search_dense(client, vector, self._config.candidates)
            sparse_hits: list[dict] = []
            if mode == "hybrid":
                found = self._search_sparse(client, query.text, self._config.sparse_candidates)
                if found is None:
                    mode = "dense"
                    fallback_note = "BM25 稀疏检索不可用，已回退 dense 单路"
                    logger.warning("%s（问题：%s）", fallback_note, query.original)
                else:
                    sparse_hits = found

            hits = _fuse_hits(
                dense_hits,
                sparse_hits,
                query,
                vector,
                mode=mode,
                dense_weight=self._config.dense_weight,
                sparse_weight=self._config.sparse_weight,
                fusion=self._config.fusion,
                rrf_k=self._config.rrf_k,
            )
        except Exception as exc:
            logger.exception("文献检索失败：%s", query.original)
            return RetrievalResult(
                trace=RetrievalTrace(
                    executed=True,
                    reason=f"检索不可用：{type(exc).__name__}",
                    index_version=version,
                    elapsed_ms=_elapsed_ms(started),
                    degraded=True,
                    mode=mode,
                )
            )

        cfg = self._config
        selected, sparse_reserved = _select(
            hits,
            query,
            mode=mode,
            min_score=cfg.min_score,
            score_margin=cfg.score_margin,
            top_k=cfg.top_k,
            sparse_reserve=cfg.sparse_reserve,
            sparse_min_score=cfg.sparse_min_score,
            lexical_weight=cfg.lexical_weight,
        )
        chunks = self._to_chunks(selected, query)

        if cfg.neighbor_expand and chunks:
            # 扩展自己会按 top_k + 2×expand 收敛，这里不能再截回 top_k，
            # 否则刚补上的相邻块会被整段砍掉（等于没扩）
            chunks = self._expand_neighbors(client, chunks, query, vector)
        else:
            chunks = chunks[: cfg.top_k]

        dense_w, sparse_w = _weights(cfg.dense_weight, cfg.sparse_weight)
        is_rrf = str(cfg.fusion).strip().lower() == "rrf"
        trace = RetrievalTrace(
            executed=True,
            candidates=len(hits),
            kept=len(chunks),
            # top_score 保持「原始向量相似度」语义，与 min_score 门槛同一把尺子
            top_score=max((c.vector_score for c in chunks), default=0.0),
            index_version=version,
            elapsed_ms=_elapsed_ms(started),
            degraded=False,
            mode=mode,
            dense_weight=dense_w if mode == "hybrid" else 1.0,
            sparse_weight=sparse_w if mode == "hybrid" else 0.0,
            fusion=("rrf" if is_rrf else "weighted") if mode == "hybrid" else "none",
            rrf_k=cfg.rrf_k if (mode == "hybrid" and is_rrf) else 0,
            sparse_reserved=sparse_reserved,
        )
        if fallback_note:
            trace = replace(trace, reason=fallback_note)

        logger.info(
            "检索完成[%s/%s]：候选 %s 条 → 留 %s 条（稀疏名额 %s，最高分 %.3f，索引 %s，%.0fms，问题：%s）",
            mode,
            trace.fusion,
            trace.candidates,
            trace.kept,
            trace.sparse_reserved,
            trace.top_score,
            version,
            trace.elapsed_ms,
            query.original,
        )
        return RetrievalResult(chunks=tuple(chunks), trace=trace)

    # ------------------------------------------------------------------ 建库
    def rebuild(self, chunks: list[TextChunk]) -> int:
        """重建索引。返回入库条数。只在 ingest 脚本里调用。"""
        if not chunks:
            return 0

        client = self._client_instance()
        if client.has_collection(self._config.collection):
            client.drop_collection(self._config.collection)
        self._loaded = False  # 重建之后要重新 load
        self._hybrid_capable = None

        hybrid = self._create_collection(client)
        self._hybrid_capable = hybrid

        total = 0
        for batch_start in range(0, len(chunks), INSERT_BATCH):
            batch = chunks[batch_start : batch_start + INSERT_BATCH]
            vectors = self._embedding.encode([chunk.text for chunk in batch])
            rows = [
                {
                    "id": _chunk_id(chunk),
                    "doc_id": chunk.doc_id or chunk.source,
                    "doc_title": chunk.source,
                    "page": int(chunk.page),
                    "chunk_seq": int(chunk.seq),
                    "text": chunk.text,
                    "vector": vector,
                    # sparse 字段由 BM25 Function 从 text 自动生成，不用手动写
                }
                for chunk, vector in zip(batch, vectors)
            ]
            client.insert(collection_name=self._config.collection, data=rows)
            total += len(rows)
            logger.info("已入库 %s/%s", total, len(chunks))

        # 关键：不 flush 的话新数据可能还在内存缓冲里，紧接着检索会查不到，
        # 「刚建完索引却搜不出东西」十有八九是漏了这一步
        client.flush(self._config.collection)
        client.load_collection(self._config.collection)
        self._loaded = True
        return total

    def write_manifest(
        self, chunks: list[TextChunk], sources: list[str] | None = None
    ) -> IndexManifest:
        manifest = IndexManifest.build(
            embedding_model=self._config.embedding_model,
            chunk_size=self._config.chunk_size,
            chunk_overlap=self._config.chunk_overlap,
            chunks=len(chunks),
            documents=[chunk.source for chunk in chunks],
            sources=sources,
            extra={
                "schema": (
                    HYBRID_SCHEMA
                    if self._hybrid_capable and self._analyzer == "jieba"
                    else ("hybrid-dense-bm25-v1" if self._hybrid_capable else "dense-v0")
                ),
                "analyzer": self._analyzer,
                # 切片清洗规则版本：规则升级后旧索引必须重建，版本指纹随之变化
                "cleaning": CLEANING_VERSION,
                "retrieval_mode": self.configured_mode,
                "fusion": str(self._config.fusion).strip().lower(),
                "rrf_k": self._config.rrf_k,
                "dense_weight": self._config.dense_weight,
                "sparse_weight": self._config.sparse_weight,
                "sparse_reserve": self._config.sparse_reserve,
                "sparse_min_score": self._config.sparse_min_score,
            },
        )
        manifest.save(self._manifest_path())
        self._manifest = manifest
        self._manifest_loaded = True
        return manifest

    # ------------------------------------------------------------------ 内部
    def _search_dense(self, client, vector: list[float], limit: int) -> list[dict]:
        results = client.search(
            collection_name=self._config.collection,
            data=[vector],
            anns_field=DENSE_FIELD,
            limit=limit,
            output_fields=OUTPUT_FIELDS,
            search_params={"metric_type": "COSINE"},
        )
        return list(results[0]) if results else []

    def _search_sparse(self, client, query_text: str, limit: int) -> list[dict] | None:
        """BM25 稀疏路。失败返回 None，由调用方回退到 dense 单路。"""
        try:
            results = client.search(
                collection_name=self._config.collection,
                data=[query_text],
                anns_field=SPARSE_FIELD,
                limit=limit,
                output_fields=SPARSE_OUTPUT_FIELDS,
                search_params={"metric_type": "BM25"},
            )
            return list(results[0]) if results else []
        except Exception as exc:
            logger.warning("BM25 稀疏检索失败：%s", exc)
            return None

    def _effective_mode(self, client) -> str:
        if self.configured_mode != "hybrid":
            return "dense"
        if not self._schema_has_sparse(client):
            logger.warning(
                "索引缺少 sparse 字段（旧版索引），本次按 dense 单路检索；"
                "请重新执行 python -m app.ingest 以启用混合检索"
            )
            return "dense"
        return "hybrid"

    def _schema_has_sparse(self, client) -> bool:
        if self._hybrid_capable is not None:
            return self._hybrid_capable
        try:
            info = client.describe_collection(self._config.collection)
            names = {field.get("name") for field in info.get("fields", [])}
            self._hybrid_capable = SPARSE_FIELD in names
        except Exception as exc:
            logger.warning("读取集合结构失败，按「无 sparse 字段」处理：%s", exc)
            self._hybrid_capable = False
        return self._hybrid_capable

    def _to_chunks(self, hits: list[dict], query: RetrievalQuery) -> list[RetrievedChunk]:
        chunks: list[RetrievedChunk] = []
        seen: set[str] = set()

        for hit in hits:
            entity = hit.get("entity", {}) or {}
            text = (entity.get("text") or "").strip()
            if not text:
                continue

            fingerprint = text[:120]
            if fingerprint in seen:
                continue
            seen.add(fingerprint)

            chunk_id = str(hit.get("id") or "")
            doc_id = str(entity.get("doc_id") or entity.get("doc_title") or "")
            doc_title = str(entity.get("doc_title") or "未知来源")
            page = int(entity.get("page") or 0)

            chunks.append(
                RetrievedChunk(
                    chunk_id=chunk_id,
                    doc_id=doc_id,
                    doc_title=doc_title,
                    page=page,
                    text=text,
                    score=float(hit.get("score") or 0.0),
                    vector_score=float(hit.get("vector_score") or 0.0),
                    sparse_score=float(hit.get("sparse_score") or 0.0),
                    lexical_score=float(hit.get("lexical") or 0.0),
                    sparse_only=bool(hit.get("sparse_only") or False),
                )
            )
        return chunks

    def _expand_neighbors(
        self,
        client,
        kept: list[RetrievedChunk],
        query: RetrievalQuery,
        query_vector: list[float],
    ) -> list[RetrievedChunk]:
        """取锚点块前后各一块，补齐被切断的上下文。失败不影响主结果。

        扩展块按自己的文本现算余弦，低于 60% 的直接丢掉；继承锚点分数
        只用于排序，不能拿来当它贴题的证明。
        """
        wanted: list[str] = []
        for chunk in kept[: self._config.top_k]:
            doc_id, seq = _split_chunk_id(chunk.chunk_id)
            if not doc_id:
                continue
            for offset in (-1, 1):
                if seq + offset >= 0:
                    wanted.append(f"{doc_id}:{seq + offset:04d}")

        if not wanted:
            return kept

        try:
            rows = client.query(
                collection_name=self._config.collection,
                filter=f"id in {json.dumps(wanted, ensure_ascii=False)}",
                output_fields=OUTPUT_FIELDS,
            )
        except Exception:
            logger.warning("相邻块扩展失败，已跳过：%s", query.original)
            return kept

        existing = {chunk.chunk_id for chunk in kept}
        anchor_score = {chunk.chunk_id: chunk.score for chunk in kept}
        try:
            vectors = self._embedding.encode([row.get("text") or "" for row in rows])
        except Exception:
            logger.warning("相邻块相似度计算失败，已跳过：%s", query.original)
            return kept
        if len(vectors) != len(rows):
            logger.warning("相邻块向量数不匹配，已跳过扩展：%s", query.original)
            return kept
        neighbors: list[RetrievedChunk] = []

        for row, vector in zip(rows, vectors):
            chunk_id = str(row.get("id") or "")
            if not chunk_id or chunk_id in existing:
                continue
            doc_id, seq = _split_chunk_id(chunk_id)
            seq = int(row.get("chunk_seq") or seq)
            # 继承锚点分数并轻微打折：它是「上下文补充」，不是独立命中
            parent = max(
                (
                    score
                    for cid, score in anchor_score.items()
                    if cid.startswith(f"{doc_id}:") and abs(_split_chunk_id(cid)[1] - seq) == 1
                ),
                default=0.0,
            )
            cosine = _cosine(query_vector, vector)
            if cosine < MIN_COSINE_SIMILARITY:
                continue
            neighbors.append(
                RetrievedChunk(
                    chunk_id=chunk_id,
                    doc_id=str(row.get("doc_id") or doc_id),
                    doc_title=str(row.get("doc_title") or "未知来源"),
                    page=int(row.get("page") or 0),
                    text=(row.get("text") or "").strip(),
                    score=parent * 0.95,
                    vector_score=cosine,
                    lexical_score=_lexical_score(query, row.get("text") or ""),
                    expanded=True,
                )
            )

        limit = self._config.top_k + 2 * max(self._config.neighbor_expand, 0)
        # 直接命中保持原有排序（融合分）排在最前，扩展块按继承分附在后面。
        # 不再统一排序：否则扩展块会按向量分插回锚点中间，把融合排序打乱
        return (kept + sorted(neighbors, key=lambda chunk: chunk.score, reverse=True))[:limit]

    def _create_collection(self, client) -> bool:
        """显式 schema，而不是快速建表。

        dense 向量 + BM25 稀疏向量双字段；text 开 enable_analyzer 供 BM25 分词。
        返回是否建成混合 schema（老版本 pymilvus 不支持 Function 时退回纯 dense）。
        """
        from pymilvus import DataType, MilvusClient

        schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=64)
        schema.add_field("doc_id", DataType.VARCHAR, max_length=128)
        schema.add_field("doc_title", DataType.VARCHAR, max_length=256)
        schema.add_field("page", DataType.INT16)
        schema.add_field("chunk_seq", DataType.INT32)
        # 中文按 UTF-8 存，一个汉字占 3 字节；400 字片段留足余量。
        # analyzer 必须用 jieba：默认 standard 不切中文词，BM25 会把整段当
        # 一个 token，专有词全查不到（实测 50 条问题里 33 条稀疏路为空）。
        text_kwargs: dict = {"max_length": 8192, "enable_analyzer": True}
        try:
            import jieba  # noqa: F401  # Milvus Lite 的 jieba analyzer 需要本机有这个包
        except ImportError:
            self._analyzer = "standard"
            logger.warning(
                "未安装 jieba，BM25 退回 standard analyzer（中文不分词，稀疏路召回会明显变差）"
            )
        else:
            self._analyzer = "jieba"
            text_kwargs["analyzer_params"] = BM25_ANALYZER
        schema.add_field(TEXT_FIELD, DataType.VARCHAR, **text_kwargs)
        schema.add_field(DENSE_FIELD, DataType.FLOAT_VECTOR, dim=self._embedding.dimension)

        hybrid = False
        try:
            from pymilvus import Function, FunctionType

            schema.add_field(SPARSE_FIELD, DataType.SPARSE_FLOAT_VECTOR)
            schema.add_function(
                Function(
                    name=BM25_FUNCTION,
                    function_type=FunctionType.BM25,
                    input_field_names=[TEXT_FIELD],
                    output_field_names=[SPARSE_FIELD],
                )
            )
            hybrid = True
        except (ImportError, AttributeError, TypeError) as exc:
            # pymilvus < 2.5 没有 BM25 Function：仍建纯 dense 集合，
            # 检索时 _schema_has_sparse 会自动回退，服务不受影响
            logger.warning("当前 pymilvus 不支持 BM25 Function，仅建 dense 索引：%s", exc)

        index_params = MilvusClient.prepare_index_params()
        index_params.add_index(
            field_name=DENSE_FIELD,
            index_type="FLAT",  # Milvus Lite 只支持 FLAT；数据量上来再换 IVF
            metric_type="COSINE",
        )
        if hybrid:
            index_params.add_index(
                field_name=SPARSE_FIELD,
                index_type="SPARSE_INVERTED_INDEX",
                metric_type="BM25",
            )
        client.create_collection(
            collection_name=self._config.collection,
            schema=schema,
            index_params=index_params,
        )
        return hybrid

    def _ensure_loaded(self) -> None:
        """Milvus 的集合要先 load 进内存才能检索，且每个进程只需做一次。"""
        if self._loaded:
            return
        with self._init_lock:
            if self._loaded:
                return
            self._client_instance().load_collection(self._config.collection)
            self._loaded = True

    def _load_manifest(self) -> IndexManifest | None:
        if self._manifest_loaded:
            return self._manifest
        self._manifest = IndexManifest.load(self._manifest_path())
        self._manifest_loaded = True
        return self._manifest

    def _manifest_path(self):
        path = self._config.manifest_path
        return path if path.is_absolute() else PROJECT_ROOT / path

    def _client_instance(self):
        if self._client is None:
            with self._init_lock:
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


# --------------------------------------------------------------------------- #
# 双路融合 + 最终选择（纯函数，生产与 recall@k 标定共用同一份逻辑）
# --------------------------------------------------------------------------- #
def _fuse_hits(
    dense_hits: list[dict],
    sparse_hits: list[dict],
    query: RetrievalQuery,
    query_vector: list[float],
    *,
    mode: str,
    dense_weight: float,
    sparse_weight: float,
    fusion: str = "weighted",
    rrf_k: int = 60,
) -> list[dict]:
    """把 dense / sparse 两路命中合成一份带融合分的候选列表。

    Milvus 的 BM25 检索返回负分（越负越相关），这里取绝对值统一成「越大越好」。

    weighted（旧行为）：两路各自 min-max 归一化后加权求和。缺点是单路命中的
        分数被自己的权重封顶，字面对上的 BM25 独有块永远排在双路命中之后。
    rrf（倒数排名融合）：score = Σ w/(rrf_k + rank)。只看名次不看分数量纲，
        单路命中拿到的是「这一路第几名」的完整贡献，不会被归一化压到 0；
        双路命中自然叠加。最后 min-max 回 0~1，保持 score 的对外语义。

    两种模式都会给 BM25 独有命中补算 vector_score（用稀疏路取回的向量现算
    余弦），供门槛判断与 sparse_min_score 兜底使用。
    """
    dense_records = [_as_record(hit, sparse=False) for hit in dense_hits]
    if mode != "hybrid":
        for record in dense_records:
            record["score"] = record["vector_score"]
            record["lexical"] = _lexical_score(query, _text_of(record))
        return sorted(dense_records, key=lambda r: r["score"], reverse=True)

    dw, sw = _weights(dense_weight, sparse_weight)
    sparse_records = [_as_record(hit, sparse=True) for hit in sparse_hits]

    # 名次表：RRF 只认「这一路排第几」，1-based
    dense_rank = {r["id"]: i + 1 for i, r in enumerate(dense_records)}
    sparse_rank = {r["id"]: i + 1 for i, r in enumerate(sparse_records)}

    by_id: dict[str, dict] = {}
    for record in dense_records:
        record["score"] = 0.0
        record["sparse_only"] = False
        record["lexical"] = _lexical_score(query, _text_of(record))
        by_id[record["id"]] = record

    for record in sparse_records:
        existing = by_id.get(record["id"])
        if existing is None:
            # BM25 独有命中：取回的 vector 现算余弦，供门槛 / 质量兜底使用
            vector = record["entity"].get(DENSE_FIELD) or []
            record["vector_score"] = _cosine(query_vector, vector)
            record["sparse_only"] = True
            record["lexical"] = _lexical_score(query, _text_of(record))
            by_id[record["id"]] = record
        else:
            existing["sparse_score"] = record["sparse_score"]
            existing["sparse_only"] = False

    if str(fusion).strip().lower() == "rrf":
        k = max(1, int(rrf_k))
        for cid, record in by_id.items():
            score = 0.0
            if cid in dense_rank:
                score += dw / (k + dense_rank[cid])
            if cid in sparse_rank:
                score += sw / (k + sparse_rank[cid])
            record["score"] = score
        # RRF 原始分是 0.0x 量级；线性映射回 0~1，排序不变，对外分数语义不变
        norm = _minmax({cid: r["score"] for cid, r in by_id.items()})
        for cid, record in by_id.items():
            record["score"] = norm.get(cid, 0.0)
    else:
        dense_norm = _minmax({r["id"]: r["vector_score"] for r in dense_records})
        sparse_norm = _minmax({r["id"]: r["sparse_score"] for r in sparse_records})
        for cid, record in by_id.items():
            record["score"] = (
                dw * dense_norm.get(cid, 0.0) + sw * sparse_norm.get(cid, 0.0)
            )

    return sorted(
        by_id.values(), key=lambda r: (r["score"], r["lexical"]), reverse=True
    )


def _select(
    records: list[dict],
    query: RetrievalQuery,
    *,
    mode: str,
    min_score: float,
    score_margin: float,
    top_k: int,
    sparse_reserve: int,
    sparse_min_score: float,
    lexical_weight: float,
) -> tuple[list[dict], int]:
    """门槛 + 稀疏名额 + top_k，返回 (最终记录, 实际用掉的名额数)。

    绝对下限 / 相对最高分两道门槛仍只作用在 vector_score 上，且绝对下限
    不会低于 MIN_COSINE_SIMILARITY（60% 硬门槛）。sparse_reserve 是
    「BM25 独有命中的保底名额」：从词法确实命中的块里按融合分取前 N 个，
    占 top_k 里的槽位（不是额外追加）；但它同样不能越过 60% 余弦硬门槛，
    sparse_min_score 只能在此基础上再提高要求。
    """
    if not records:
        return [], 0

    configured = min_score if query.min_score is None else query.min_score
    absolute = max(MIN_COSINE_SIMILARITY, configured)
    best = max(record["vector_score"] for record in records)
    floor = max(absolute, best - score_margin)

    if mode != "hybrid":
        weight = min(max(lexical_weight, 0.0), 1.0)
        passed = [r for r in records if r["vector_score"] >= floor]
        passed.sort(
            key=lambda r: r["vector_score"] * (1 - weight) + r["lexical"] * weight,
            reverse=True,
        )
        return passed[:top_k], 0

    passed = [r for r in records if r["vector_score"] >= floor]

    reserved: list[dict] = []
    if sparse_reserve > 0:
        passed_ids = {r["id"] for r in passed}
        eligible = [
            r
            for r in records
            if r["id"] not in passed_ids
            and r.get("sparse_only")
            and r["sparse_score"] > 0
            and r["vector_score"] >= max(MIN_COSINE_SIMILARITY, sparse_min_score)
        ]
        eligible.sort(key=lambda r: (r["score"], r["lexical"]), reverse=True)
        reserved = eligible[: min(sparse_reserve, top_k)]

    reserved_ids = {r["id"] for r in reserved}
    main = [r for r in passed if r["id"] not in reserved_ids]
    main.sort(key=lambda r: (r["score"], r["lexical"]), reverse=True)
    slots = max(0, top_k - len(reserved))
    final = main[:slots] + reserved
    final.sort(key=lambda r: (r["score"], r["lexical"]), reverse=True)
    return final, len(reserved)


def _as_record(hit: dict, *, sparse: bool) -> dict:
    entity = hit.get("entity", {}) or {}
    distance = float(hit.get("distance") or 0.0)
    return {
        "id": str(hit.get("id") or ""),
        "entity": entity,
        # BM25 距离是负数（越负越相关）；取绝对值后两路都是「越大越好」
        "vector_score": 0.0 if sparse else distance,
        "sparse_score": abs(distance) if sparse else 0.0,
        "sparse_only": sparse,
        "score": 0.0,
        "lexical": 0.0,
    }


def _weights(dense_weight: float, sparse_weight: float) -> tuple[float, float]:
    """权重归一化到和为 1；都是 0 或负数时退回等权。"""
    dense = max(0.0, float(dense_weight))
    sparse = max(0.0, float(sparse_weight))
    total = dense + sparse
    if total <= 0:
        return 0.5, 0.5
    return dense / total, sparse / total


def _minmax(scores: dict[str, float]) -> dict[str, float]:
    if not scores:
        return {}
    low, high = min(scores.values()), max(scores.values())
    if high - low < 1e-9:
        return {key: 1.0 for key in scores}
    return {key: (value - low) / (high - low) for key, value in scores.items()}


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def _text_of(record: dict) -> str:
    return str(record.get("entity", {}).get("text") or "")


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def make_chunk_id(doc_id: str, seq: int) -> str:
    """块标识生成规则：Milvus 主键与 MySQL 切片映射表共用，避免两处漂移。"""
    return f"{doc_id}:{seq:04d}"


def _chunk_id(chunk: TextChunk) -> str:
    return make_chunk_id(chunk.doc_id or chunk.source, chunk.seq)


def _split_chunk_id(chunk_id: str) -> tuple[str, int]:
    """chunk_id 形如「doc:0007」。老数据没有这个格式时返回 ("", 0)。"""
    if ":" not in chunk_id:
        return "", 0
    doc_id, _, seq = chunk_id.rpartition(":")
    try:
        return doc_id, int(seq)
    except ValueError:
        return doc_id, 0


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _preview(names: list[str], limit: int = 3) -> str:
    """只列前几个文件名：健康检查的 detail 是给人看的一句话，不是清单。"""
    shown = "、".join(names[:limit])
    return f"{shown} 等" if len(names) > limit else shown


def _lexical_score(query: RetrievalQuery, text: str) -> float:
    """字面重合度 0~1。

    中文没分词器，用字二元组重合（检索领域的通行替代）；再给「查询词原样出现」
    加成——药品名、检查名这类词错一个字就是另一个东西。
    """
    if not text:
        return 0.0

    cleaned_query = _clean(query.original or query.text)
    cleaned_text = _clean(text)
    query_grams = _grams(cleaned_query)
    text_grams = _grams(cleaned_text)

    dice = (
        len(query_grams & text_grams) / len(query_grams)
        if query_grams
        else 0.0
    )

    term_hit = 0.0
    terms = [term for term in query.terms if term]
    if terms:
        term_hit = sum(1 for term in terms if term in text) / len(terms)

    return min(1.0, 0.6 * dice + 0.4 * term_hit)


def _clean(text: str) -> str:
    return "".join(ch for ch in (text or "") if not ch.isspace())


def _grams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)}
