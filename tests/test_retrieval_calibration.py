"""recall@k 标定产物的回归测试。

两类测试：
    1. 融合/选择的纯函数行为：RRF 只看名次、稀疏名额占 top_k 槽位、
       sparse_min_score 兜底、trace 与接口 schema 能透出标定字段。
    2. 守卫：build_settings() 加载到的默认值必须就是标定后的那组数，
       避免有人「顺手」把权重或名额改回旧值而不重新评测。

参数是怎么选出来的见 tests/eval/tune_recall.py 与 README「检索参数标定」。
"""

from __future__ import annotations

import math

from app.config import build_settings
from app.contexts.consultation.domain.model.retrieval import RetrievalQuery
from app.contexts.consultation.infrastructure.milvus_retriever import _fuse_hits, _select
from app.contexts.consultation.interfaces.http.schemas import RetrievalInfo


def _query() -> RetrievalQuery:
    return RetrievalQuery(
        text="高血压 用药", original="高血压患者怎么用药", terms=("高血压", "用药")
    )


def _hit(chunk_id: str, distance: float, text: str, vector=None) -> dict:
    entity = {"text": text, "doc_id": "doc", "doc_title": "研究", "page": 1, "chunk_seq": 0}
    if vector is not None:
        entity["vector"] = vector
    return {"id": chunk_id, "distance": distance, "entity": entity}


def _scores(records: list[dict]) -> dict[str, float]:
    return {r["id"]: round(r["score"], 6) for r in records}


# --------------------------------------------------------------------------- #
# RRF：倒数排名融合
# --------------------------------------------------------------------------- #
def test_rrf_score_depends_only_on_rank_not_score_magnitude():
    """RRF 的核心性质：名次不变时，两路分数的绝对值怎么变都不影响融合分。

    这也是它和 weighted 的分水岭——weighted 走 min-max，中间名次会因分差变化
    而移动。本语料里分数强度本身有判别力，所以实测 weighted 更优（见 README）。
    """
    q, vector = _query(), [1.0, 0.0]
    # sparse 固定；dense 保持 a>b>c 的名次，只拉开/压扁分差
    sparse = [_hit("a", -2.0, "高血压 用药 指南"), _hit("c", -1.0, "用药 副作用")]
    dense_even = [_hit("a", 0.9, "高血压 用药 指南"), _hit("b", 0.8, "糖尿病 饮食"), _hit("c", 0.7, "用药 副作用")]
    dense_spread = [_hit("a", 0.99, "高血压 用药 指南"), _hit("b", 0.5, "糖尿病 饮食"), _hit("c", 0.1, "用药 副作用")]

    kw = dict(mode="hybrid", dense_weight=0.7, sparse_weight=0.3, fusion="rrf", rrf_k=60)
    rrf_even = _scores(_fuse_hits(dense_even, sparse, q, vector, **kw))
    rrf_spread = _scores(_fuse_hits(dense_spread, sparse, q, vector, **kw))

    assert rrf_even == rrf_spread  # 名次相同 → RRF 分完全一致
    assert rrf_even["a"] == 1.0  # min-max 归一化后最高分为 1，保持 score 对外语义
    assert all(0.0 <= s <= 1.0 for s in rrf_even.values())

    weighted_kw = dict(kw, fusion="weighted")
    weighted_even = _scores(_fuse_hits(dense_even, sparse, q, vector, **weighted_kw))
    weighted_spread = _scores(_fuse_hits(dense_spread, sparse, q, vector, **weighted_kw))
    assert weighted_even != weighted_spread  # 加权融合确实会随分差变化


def test_rrf_dual_path_hit_outranks_single_path():
    """双路命中自然叠加：c 虽在两路都不是第一，也应超过只在 dense 第二的 b。"""
    q, vector = _query(), [1.0, 0.0]
    dense = [
        _hit("a", 0.9, "高血压 用药 指南"),
        _hit("b", 0.8, "糖尿病 饮食"),
        _hit("c", 0.7, "用药 副作用"),
    ]
    sparse = [
        _hit("a", -2.0, "高血压 用药 指南"),
        _hit("c", -1.0, "用药 副作用"),
        _hit("d", -0.5, "用药 注意事项", [1.0, 0.0]),
    ]

    records = _fuse_hits(
        dense, sparse, q, vector,
        mode="hybrid", dense_weight=0.7, sparse_weight=0.3,
        fusion="rrf", rrf_k=60,
    )
    by_id = {r["id"]: r for r in records}

    assert records[0]["id"] == "a"  # 两路都排第一
    assert by_id["c"]["score"] > by_id["b"]["score"]  # 双路叠加 > dense 单路第二
    assert by_id["d"]["sparse_only"] is True  # BM25 独有命中仍进入候选池
    assert by_id["d"]["vector_score"] > 0  # 用取回的向量现算余弦


# --------------------------------------------------------------------------- #
# 稀疏名额：BM25 独有命中绕过 dense 余弦门槛
# --------------------------------------------------------------------------- #
def _unit_vector(cosine: float) -> list[float]:
    """构造与 query 向量 (1, 0) 余弦为 cosine 的单位向量。"""
    return [cosine, math.sqrt(max(0.0, 1 - cosine * cosine))]


def _reserve_case(cosine: float = 0.65):
    """a/b 过 dense 门槛，c 是「字面对上」的 BM25 独有命中。

    c 的余弦默认 0.65：过了 60% 硬门槛，但低于「最高分 - score_margin」的
    相对门槛（0.9 - 0.10 = 0.80），所以只有稀疏名额能把它捞回来。
    """
    q, vector = _query(), [1.0, 0.0]
    dense = [_hit("a", 0.9, "高血压 用药 指南"), _hit("b", 0.85, "高血压 随访")]
    sparse = [
        _hit("a", -2.0, "高血压 用药 指南"),
        _hit("c", -1.5, "氨氯地平 用药 剂量", _unit_vector(cosine)),
    ]
    fused = _fuse_hits(
        dense, sparse, q, vector,
        mode="hybrid", dense_weight=0.7, sparse_weight=0.3, fusion="weighted",
    )
    return q, fused


def _select_reserve(fused, q, *, reserve: int, floor: float = 0.0):
    return _select(
        fused, q,
        mode="hybrid",
        min_score=0.55,
        score_margin=0.10,
        top_k=2,
        sparse_reserve=reserve,
        sparse_min_score=floor,
        lexical_weight=0.35,
    )


def test_without_reserve_bm25_only_hit_is_blocked_by_dense_gate():
    q, fused = _reserve_case()
    final, used = _select_reserve(fused, q, reserve=0)
    assert used == 0
    assert "c" not in [r["id"] for r in final]
    assert [r["id"] for r in final] == ["a", "b"]


def test_sparse_reserve_admits_bm25_only_hit_and_occupies_a_top_k_slot():
    q, fused = _reserve_case()
    final, used = _select_reserve(fused, q, reserve=1)

    assert used == 1
    ids = [r["id"] for r in final]
    assert "c" in ids  # 过了 60% 硬门槛，但低于「最高分 - margin」的相对门槛，靠名额入选
    assert "b" not in ids  # 名额占的是 top_k 内槽位，不是额外追加
    assert len(final) == 2  # 不会超出 top_k


def test_sparse_min_score_blocks_unrelated_reserved_hit():
    q, fused = _reserve_case()
    # sparse_min_score 只能在 60% 硬门槛之上再收紧：0.65 → 0.70 就挡掉
    final, used = _select_reserve(fused, q, reserve=1, floor=0.70)
    assert used == 0
    assert "c" not in [r["id"] for r in final]


def test_sparse_min_score_cannot_lower_the_hard_cosine_floor():
    """sparse_min_score 配成 0 也不能让低于 60% 余弦的块进答案。"""
    q, fused = _reserve_case(cosine=0.55)
    final, used = _select_reserve(fused, q, reserve=1, floor=0.0)
    assert used == 0
    assert "c" not in [r["id"] for r in final]


def test_sparse_reserve_never_exceeds_top_k():
    q, fused = _reserve_case()
    # 名额给得比 top_k 还大，也不能把结果撑爆
    final, used = _select_reserve(fused, q, reserve=5)
    assert len(final) <= 2
    assert used <= 2


# --------------------------------------------------------------------------- #
# 守卫：标定后的默认值与接口契约
# --------------------------------------------------------------------------- #
def test_calibrated_defaults_are_loaded():
    """这组数来自 recall@k 网格搜索；改动前请重新跑 tests/eval/tune_recall.py。"""
    rag = build_settings().rag
    assert rag.retrieval_mode == "hybrid"
    assert rag.fusion == "weighted"  # RRF 实测不占优，保留为备选
    assert (rag.dense_weight, rag.sparse_weight) == (0.7, 0.3)
    assert rag.sparse_reserve == 1
    assert rag.sparse_min_score == 0.60
    assert (rag.candidates, rag.sparse_candidates) == (12, 12)


def test_retrieval_info_exposes_fusion_and_reserved_fields():
    """trace.as_dict() 会输出这些字段，mappers 按 model_fields 过滤；缺字段就会被丢掉。"""
    assert {"fusion", "rrf_k", "sparse_reserved"} <= set(RetrievalInfo.model_fields)
    info = RetrievalInfo(fusion="weighted", rrf_k=0, sparse_reserved=1)
    assert info.fusion == "weighted"
    assert info.sparse_reserved == 1
    # 老记录（无这些字段）仍能正常构造
    legacy = RetrievalInfo(executed=True, mode="dense")
    assert legacy.fusion == ""
    assert legacy.sparse_reserved == 0
