"""混合检索（dense 向量 + BM25 稀疏）测试。

覆盖三件事：
    1. 双路融合的纯函数（归一化、权重、稀疏独有命中补算余弦）
    2. 旧索引 / BM25 失败时自动回退 dense，且 trace 说清楚原因
    3. 真实 Milvus Lite 小集合上的端到端混合检索（含 BM25 Function 建 schema）

会话与缓存的验证见 test_session_without_redis.py。
"""

from __future__ import annotations

from dataclasses import replace

from app.config import RagConfig, build_settings
from app.contexts.consultation.domain.model.retrieval import RetrievalQuery, RetrievalTrace
from app.contexts.consultation.infrastructure.index_manifest import IndexManifest
from app.contexts.consultation.infrastructure.milvus_retriever import (
    HYBRID_SCHEMA,
    MilvusRetriever,
    _cosine,
    _fuse_hits,
    _minmax,
    _weights,
)
from app.contexts.consultation.infrastructure.pdf_loader import TextChunk


def _config(**overrides) -> RagConfig:
    base = RagConfig(
        embedding_model="test-model",
        milvus_uri="./unused.db",
        collection="test_collection",
        top_k=4,
    )
    return replace(
        base,
        min_score=0.0,
        score_margin=1.0,
        neighbor_expand=0,
        retrieval_mode="hybrid",
        dense_weight=0.6,
        sparse_weight=0.4,
        sparse_candidates=12,
        candidates=12,
        **overrides,
    )


def _query() -> RetrievalQuery:
    return RetrievalQuery(text="高血压 用药", original="高血压患者怎么用药", terms=("高血压", "用药"))


def _hit(chunk_id: str, distance: float, text: str, vector=None) -> dict:
    entity = {"text": text, "doc_id": "doc", "doc_title": "研究", "page": 1, "chunk_seq": 0}
    if vector is not None:
        entity["vector"] = vector
    return {"id": chunk_id, "distance": distance, "entity": entity}


# --------------------------------------------------------------------------- #
# 融合纯函数
# --------------------------------------------------------------------------- #
def test_weights_are_normalized_and_zero_safe():
    assert _weights(0.6, 0.4) == (0.6, 0.4)
    assert _weights(3, 1) == (0.75, 0.25)
    assert _weights(0, 0) == (0.5, 0.5)


def test_minmax_and_cosine():
    assert _minmax({"a": 0.2, "b": 0.8}) == {"a": 0.0, "b": 1.0}
    assert _minmax({"a": 0.5}) == {"a": 1.0}  # 只有一条时不该除零
    assert _minmax({}) == {}
    assert _cosine([1, 0], [1, 0]) == 1.0
    assert _cosine([1, 0], [0, 1]) == 0.0
    assert _cosine([], [1, 0]) == 0.0


def test_dense_mode_uses_raw_cosine_as_score():
    dense = [_hit("a", 0.9, "高血压 用药"), _hit("b", 0.6, "糖尿病 饮食")]

    records = _fuse_hits(dense, [], _query(), [1, 0], mode="dense", dense_weight=0.6, sparse_weight=0.4)

    assert [r["id"] for r in records] == ["a", "b"]
    assert records[0]["score"] == 0.9
    assert records[0]["sparse_score"] == 0.0


def test_hybrid_prefers_chunk_hit_by_both_paths():
    dense = [_hit("a", 0.9, "高血压 用药 指南"), _hit("b", 0.7, "糖尿病 饮食")]
    # Milvus 的 BM25 距离是负数：越负越相关
    sparse = [
        _hit("a", -2.0, "高血压 用药 指南"),
        _hit("c", -1.5, "高血压 用药 副作用", [0.9, 0.1]),
        _hit("d", -1.0, "用药 注意事项", [0.8, 0.2]),
    ]

    records = _fuse_hits(
        dense, sparse, _query(), [1.0, 0.0], mode="hybrid", dense_weight=0.6, sparse_weight=0.4
    )

    assert records[0]["id"] == "a"  # 双路都命中，融合分最高
    both = {r["id"]: r for r in records}
    assert both["a"]["sparse_score"] == 2.0  # 负距离已取绝对值
    assert both["c"]["sparse_score"] == 1.5
    assert both["c"]["vector_score"] > 0  # 稀疏独有命中，用取回的向量现算余弦
    assert both["c"]["score"] > 0  # BM25 独有命中也能拿到融合分
    assert "d" in both  # 稀疏路的候选没有被 dense 结果吞掉


# --------------------------------------------------------------------------- #
# 回退与配置
# --------------------------------------------------------------------------- #
class _FakeEmbedding:
    dimension = 2

    def encode_one(self, text: str) -> list[float]:
        return [1.0, 0.0]


class _FakeClient:
    def has_collection(self, name: str) -> bool:
        return True


def _retriever(**overrides) -> MilvusRetriever:
    retriever = MilvusRetriever(_config(**overrides), _FakeEmbedding())
    retriever._client = _FakeClient()
    retriever._loaded = True
    retriever._manifest_loaded = True
    retriever._manifest = None
    retriever._hybrid_capable = True
    return retriever


def test_old_schema_falls_back_to_dense():
    retriever = _retriever()
    retriever._hybrid_capable = False

    assert retriever._effective_mode(_FakeClient()) == "dense"


def test_bm25_failure_falls_back_to_dense_and_marks_trace():
    retriever = _retriever()
    retriever._search_dense = lambda client, vector, limit: [
        _hit("a", 0.8, "高血压 用药"),
    ]
    retriever._search_sparse = lambda client, text, limit: None

    result = retriever.retrieve(_query())

    assert result.trace.mode == "dense"
    assert "回退" in result.trace.reason
    assert result.trace.degraded is False  # 是降级检索模式，不是问答故障
    assert len(result.chunks) == 1


def test_hybrid_trace_exposes_weights():
    retriever = _retriever()
    retriever._search_dense = lambda client, vector, limit: [
        _hit("a", 0.9, "高血压 用药"),
    ]
    retriever._search_sparse = lambda client, text, limit: [
        _hit("a", -2.0, "高血压 用药"),
    ]

    result = retriever.retrieve(_query())

    assert result.trace.mode == "hybrid"
    assert result.trace.dense_weight == 0.6
    assert result.trace.sparse_weight == 0.4


def test_trace_as_dict_exposes_mode_and_two_source_counts():
    trace = RetrievalTrace(
        executed=True, mode="hybrid", dense_weight=0.6, sparse_weight=0.4,
        graph_count=1, literature_count=2,
    )

    data = trace.as_dict()

    assert data["mode"] == "hybrid"
    assert data["graph_count"] == 1
    assert data["literature_count"] == 2


def test_manifest_schema_changes_version_and_roundtrips(tmp_path):
    kwargs = dict(
        embedding_model="m", chunk_size=400, chunk_overlap=80, chunks=10,
        documents=["a.pdf"], sources=["a.pdf"],
    )
    old = IndexManifest.build(**kwargs, extra={"schema": "dense-v0", "retrieval_mode": "dense"})
    new = IndexManifest.build(**kwargs, extra={"schema": HYBRID_SCHEMA, "retrieval_mode": "hybrid"})

    assert old.version != new.version  # 换 schema 后旧缓存自动失效

    path = tmp_path / "manifest.json"
    new.save(path)
    loaded = IndexManifest.load(path)
    assert loaded is not None
    assert loaded.extra["schema"] == HYBRID_SCHEMA
    assert loaded.extra["retrieval_mode"] == "hybrid"


def test_env_can_switch_retrieval_mode(monkeypatch):
    monkeypatch.setenv("RETRIEVAL_MODE", "dense")
    monkeypatch.setenv("RAG_DENSE_WEIGHT", "0.8")

    settings = build_settings("dev")

    assert settings.rag.retrieval_mode == "dense"
    assert settings.rag.dense_weight == 0.8


# --------------------------------------------------------------------------- #
# 真实 Milvus Lite 小集合：验证 hybrid schema 与双路检索确实能跑
# --------------------------------------------------------------------------- #
def test_real_milvus_lite_hybrid_retrieval(tmp_path):
    class TinyEmbedding:
        dimension = 4

        def encode(self, texts):
            return [self.encode_one(text) for text in texts]

        def encode_one(self, text: str) -> list[float]:
            vector = [0.1, 0.1, 0.1, 0.1]
            if "高血压" in text:
                vector[0] = 1.0
            if "糖尿病" in text:
                vector[1] = 1.0
            if "菌群" in text:
                vector[2] = 1.0
            return vector

    config = replace(
        _config(),
        milvus_uri=str(tmp_path / "hybrid.db"),
        collection="hybrid_test",
        manifest_path=tmp_path / "manifest.json",
        top_k=3,
    )
    retriever = MilvusRetriever(config, TinyEmbedding())
    chunks = [
        TextChunk(text="高血压 用药 指南 限盐", source="高血压指南", page=1, doc_id="htn", seq=0),
        TextChunk(text="糖尿病 饮食 控制 血糖", source="糖尿病研究", page=2, doc_id="dm", seq=0),
        TextChunk(text="肠道菌群 肝癌 免疫治疗", source="菌群研究", page=3, doc_id="flora", seq=0),
    ]

    try:
        total = retriever.rebuild(chunks)

        assert total == 3
        assert retriever._hybrid_capable is True  # 双字段 schema 建成

        result = retriever.retrieve(RetrievalQuery(text="高血压 用药", original="高血压用药"))

        assert result.trace.mode == "hybrid"
        assert result.trace.degraded is False
        assert result.chunks
        assert result.chunks[0].doc_id == "htn"  # dense 与 BM25 都指向高血压指南
        assert result.chunks[0].sparse_score > 0  # BM25 确实参与了融合
    finally:
        # 先关客户端，再在测试仍持有日志流时主动释放 Milvus Lite 的 gRPC server。
        # server_manager 在模块导入时注册了 atexit -> release_all -> logger.info；
        # 若留到解释器退出才释放，pytest 已关闭捕获流，会打出
        # "ValueError: I/O operation on closed file" 的非致命日志噪音。
        client = retriever._client
        if client is not None and hasattr(client, "close"):
            client.close()
        try:
            from milvus_lite.server_manager import server_manager_instance
        except ImportError:
            pass
        else:
            server_manager_instance.release_all()  # 清空 _servers，atexit 变成空操作
