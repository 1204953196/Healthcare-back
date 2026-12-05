"""用 recall@k 标定混合检索的融合算法、权重与稀疏名额。

为什么单独做一个脚本：阈值和融合方式不能靠「看着顺眼」调。这里把
「检索」（贵：向量编码 + Milvus 查询）和「融合/选择」（纯函数、便宜）拆开，
先把每条评测问题的 dense / BM25 原始命中缓存下来，再在内存里跑参数网格，
用同一份 `_fuse_hits` / `_select` 计算 recall@k ——标出来的参数就是线上会用的。

用法（后端根目录）：
    $env:PYTHONPATH = "$PWD\src"
    python -m tests.eval.tune_recall --build-cache     # 首次或重建索引后
    python -m tests.eval.tune_recall                   # 网格搜索，打印结果
    python -m tests.eval.tune_recall --report          # 只看当前线上配置的表现
    python -m tests.eval.tune_recall --compare         # 按融合算法分组复核 RRF 是否值得切换

评测集是 50 条手写问题（25 条关键词型 / 25 条口语改写型），gold 为文献 doc_id。
按 style 分层切成 train / dev，在 train 上选参数、在 dev 上复核，避免过拟合。
这是小而弱的标注集：只适合比较**相对**优劣，绝对数值不代表线上真实质量。
"""

from __future__ import annotations

import argparse
import json
import pickle
from dataclasses import replace
from itertools import product
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
CASES_PATH = EVAL_DIR / "recall_cases.json"
CACHE_PATH = EVAL_DIR / ".hits_cache.pkl"

POOL = 30  # 每路预取的候选上限（够网格里切 candidates / sparse_candidates）
TOP_K = 4  # 与生产 top_k 一致，recall@k 的 k 不超过它
K_VALUES = (1, 2, 4)


# --------------------------------------------------------------------------- #
# 缓存：把贵的检索结果落盘，网格搜索只跑纯函数
# --------------------------------------------------------------------------- #
def _plain_hit(hit: dict) -> dict:
    entity = dict(hit.get("entity") or {})
    vector = entity.get("vector")
    if vector is not None:
        try:
            entity["vector"] = [float(x) for x in vector]
        except (TypeError, ValueError):
            entity.pop("vector", None)
    return {
        "id": str(hit.get("id") or ""),
        "distance": float(hit.get("distance") or 0.0),
        "entity": entity,
    }


def build_cache() -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

    from app.config import build_settings
    from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
    from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever
    from app.shared.logging import setup_logging

    settings = build_settings()
    setup_logging("ERROR")
    if settings.rag.retrieval_mode != "hybrid":
        raise SystemExit("RETRIEVAL_MODE 必须是 hybrid，否则没有 BM25 路可标定")

    cfg = replace(settings.rag, candidates=POOL, sparse_candidates=POOL)
    retriever = MilvusRetriever(cfg, EmbeddingModel(cfg.embedding_model))
    client = retriever._client_instance()
    retriever._ensure_loaded()

    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    cache = []
    try:
        for i, case in enumerate(cases, 1):
            vector = retriever._embedding.encode_one(case["query"])
            dense = [_plain_hit(h) for h in retriever._search_dense(client, vector, POOL)]
            sparse_hits = retriever._search_sparse(client, case["query"], POOL)
            sparse = [_plain_hit(h) for h in (sparse_hits or [])]
            cache.append({"id": case["id"], "vector": vector, "dense": dense, "sparse": sparse})
            if i % 10 == 0:
                print(f"  已缓存 {i}/{len(cases)}")
    finally:
        client = retriever._client
        if client is not None and hasattr(client, "close"):
            client.close()
        try:
            from milvus_lite.server_manager import server_manager_instance
        except ImportError:
            pass
        else:
            server_manager_instance.release_all()

    CACHE_PATH.write_bytes(pickle.dumps(cache, protocol=4))
    print(f"缓存写入 {CACHE_PATH}（{len(cache)} 条）")


def load_data():
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

    from app.config import build_settings
    from app.contexts.consultation.domain.model.retrieval import RetrievalQuery
    from app.contexts.consultation.infrastructure.milvus_retriever import _fuse_hits, _select

    if not CACHE_PATH.exists():
        raise SystemExit("缺少命中缓存，请先运行：python -m tests.eval.tune_recall --build-cache")
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    cache = pickle.loads(CACHE_PATH.read_bytes())
    by_id = {row["id"]: row for row in cache}
    return cases, by_id, RetrievalQuery, _fuse_hits, _select, build_settings()


# --------------------------------------------------------------------------- #
# 评测
# --------------------------------------------------------------------------- #
def ranking(case, row, params, RetrievalQuery, _fuse_hits, _select):
    """返回 (最终入选的 doc_id 列表, 融合排序里的 doc_id 列表, 用掉的名额数)。"""
    dense = row["dense"][: params["candidates"]]
    sparse = row["sparse"][: params["sparse_candidates"]]
    query = RetrievalQuery(
        text=case["query"],
        original=case["query"],
        top_k=TOP_K,
        min_score=None,  # 让 _select 用参数里的 min_score
    )
    fused = _fuse_hits(
        dense, sparse, query, row["vector"],
        mode="hybrid",
        dense_weight=params["dense_weight"],
        sparse_weight=params["sparse_weight"],
        fusion=params["fusion"],
        rrf_k=params["rrf_k"],
    )
    final, reserved = _select(
        fused, query,
        mode="hybrid",
        min_score=params["min_score"],
        score_margin=params["score_margin"],
        top_k=TOP_K,
        sparse_reserve=params["sparse_reserve"],
        sparse_min_score=params["sparse_min_score"],
        lexical_weight=params["lexical_weight"],
    )
    docs = lambda recs: [
        str(r["entity"].get("doc_id") or r["entity"].get("doc_title") or "") for r in recs
    ]
    return docs(final), docs(fused), reserved


def evaluate(case_ids, cases, by_id, params, RetrievalQuery, _fuse_hits, _select):
    by_case = {c["id"]: c for c in cases}
    metrics = {f"recall@{k}": 0.0 for k in K_VALUES}
    metrics.update({"mrr@4": 0.0, "fused_recall@10": 0.0, "reserved_used": 0.0})
    style_hits = {"exact": [0, 0], "paraphrase": [0, 0]}  # [命中数, 总数]
    n = len(case_ids)
    if not n:
        return metrics, {}

    for cid in case_ids:
        case, row = by_case[cid], by_id[cid]
        final, fused, reserved = ranking(case, row, params, RetrievalQuery, _fuse_hits, _select)
        gold = case["gold"]
        first = next((i + 1 for i, d in enumerate(final) if d == gold), None)
        for k in K_VALUES:
            if gold in final[:k]:
                metrics[f"recall@{k}"] += 1.0
        if first:
            metrics["mrr@4"] += 1.0 / first
        if gold in fused[:10]:
            metrics["fused_recall@10"] += 1.0
        metrics["reserved_used"] += reserved
        hit = gold in final
        style_hits[case["style"]][0] += int(hit)
        style_hits[case["style"]][1] += 1

    for key in list(metrics):
        metrics[key] = round(metrics[key] / n, 4)
    style_metrics = {
        s: round(h / t, 4) if t else 0.0 for s, (h, t) in style_hits.items()
    }
    return metrics, style_metrics


def objective(metrics, style):
    """选参目标：整体 recall@4 为主，兼顾排序位置与两种问法的均衡。"""
    balanced = min(style.get("exact", 0), style.get("paraphrase", 0))
    return round(
        0.55 * metrics["recall@4"]
        + 0.20 * metrics["mrr@4"]
        + 0.15 * balanced
        + 0.10 * metrics["fused_recall@10"],
        6,
    )


def split_cases(cases):
    """按 style 分层，每类取前 2/3 做 train、后 1/3 做 dev（固定，可复现）。"""
    train, dev = [], []
    for style in ("exact", "paraphrase"):
        group = [c["id"] for c in cases if c["style"] == style]
        cut = int(len(group) * 2 / 3)
        train.extend(group[:cut])
        dev.extend(group[cut:])
    return train, dev


def grid():
    combos = []
    for fusion, rrf_k in [("weighted", 60), ("rrf", 10), ("rrf", 30), ("rrf", 60), ("rrf", 100)]:
        for dw in (0.0, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.0):
            for reserve in (0, 1, 2, 3):
                for sparse_floor in (0.0, 0.30, 0.42):
                    for margin in (0.10, 0.25, 1.0):
                        combos.append(dict(
                            fusion=fusion, rrf_k=rrf_k,
                            dense_weight=dw, sparse_weight=round(1.0 - dw, 4),
                            sparse_reserve=reserve, sparse_min_score=sparse_floor,
                            score_margin=margin,
                            min_score=0.55, lexical_weight=0.35,
                            candidates=12, sparse_candidates=12,
                        ))
    return combos


def show(tag, metrics, style, score=None):
    extra = f"  objective={score}" if score is not None else ""
    print(
        f"{tag:<12} R@1={metrics['recall@1']:.3f} R@2={metrics['recall@2']:.3f} "
        f"R@4={metrics['recall@4']:.3f} MRR@4={metrics['mrr@4']:.3f} "
        f"fusedR@10={metrics['fused_recall@10']:.3f} "
        f"exact={style.get('exact', 0):.3f} para={style.get('paraphrase', 0):.3f} "
        f"名额={metrics['reserved_used']:.2f}{extra}"
    )


def compare_fusions(cases, by_id, base_params, RetrievalQuery, _fuse_hits, _select):
    """按融合算法分组复核，回答「RRF 值不值得切换」。

    网格总榜容易被同一种 fusion 占满，只看 Top 10 会误以为别的算法没试过。
    这里把每种 (fusion, rrf_k) 在 train 上的最优参数单独拎出来，在 all / dev
    上复核；再固定名额与权重只切 fusion 做纯对照。结论写进 README 时可复现。
    """
    train, dev = split_cases(cases)
    all_ids = [c["id"] for c in cases]

    print("=== 各融合算法在 train 上的最佳参数（按 objective 排序）===\n")
    groups: dict[tuple[str, int], tuple[float, dict]] = {}
    for p in grid():
        m, s = evaluate(train, cases, by_id, p, RetrievalQuery, _fuse_hits, _select)
        obj = objective(m, s)
        key = (p["fusion"], p["rrf_k"])
        if key not in groups or obj > groups[key][0]:
            groups[key] = (obj, p)

    for key in sorted(groups, key=lambda k: -groups[k][0]):
        obj, p = groups[key]
        print(
            f"{p['fusion']:<8} k={p['rrf_k']:<3} "
            f"dw={p['dense_weight']:.1f}/sw={p['sparse_weight']:.1f} "
            f"名额={p['sparse_reserve']} 余弦下限={p['sparse_min_score']} "
            f"margin={p['score_margin']} | train_obj={obj:.4f}"
        )
        for label, ids in (("train", train), ("all", all_ids), ("dev", dev)):
            m, s = evaluate(ids, cases, by_id, p, RetrievalQuery, _fuse_hits, _select)
            show("  " + label, m, s)
        print()

    print("=== 固定名额 / 权重，仅切换 fusion 的纯对照 ===\n")
    for fusion, k in [("weighted", 60), ("rrf", 10), ("rrf", 30), ("rrf", 60), ("rrf", 100)]:
        p = dict(base_params, fusion=fusion, rrf_k=k)
        mt, st = evaluate(train, cases, by_id, p, RetrievalQuery, _fuse_hits, _select)
        ma, sa = evaluate(all_ids, cases, by_id, p, RetrievalQuery, _fuse_hits, _select)
        print(f"{fusion:<8} k={k:<3} train_obj={objective(mt, st):.4f}")
        show("  all", ma, sa)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-cache", action="store_true")
    ap.add_argument("--report", action="store_true", help="只评估当前线上配置")
    ap.add_argument("--compare", action="store_true", help="按融合算法分组复核 RRF 是否值得切换")
    args = ap.parse_args()
    if args.build_cache:
        build_cache()
        return

    cases, by_id, RetrievalQuery, _fuse_hits, _select, settings = load_data()
    cfg = settings.rag
    train, dev = split_cases(cases)
    all_ids = [c["id"] for c in cases]

    online = dict(
        fusion=cfg.fusion, rrf_k=cfg.rrf_k,
        dense_weight=cfg.dense_weight, sparse_weight=cfg.sparse_weight,
        sparse_reserve=cfg.sparse_reserve, sparse_min_score=cfg.sparse_min_score,
        score_margin=cfg.score_margin, min_score=cfg.min_score,
        lexical_weight=cfg.lexical_weight,
        candidates=cfg.candidates, sparse_candidates=cfg.sparse_candidates,
    )

    # 标定前的旧基线，用来量化「这次调参带来了多少提升」。
    # 线上配置已经固化成标定值，若还拿 online 当 base，复核段会变成自己和自己比。
    legacy = dict(
        online,
        dense_weight=0.6, sparse_weight=0.4,
        sparse_reserve=0, fusion="weighted", rrf_k=60,
    )

    print(f"评测集 {len(cases)} 条（train {len(train)} / dev {len(dev)}），top_k={TOP_K}\n")
    print("=== 当前线上配置（recall@k 标定值）===")
    m, s = evaluate(all_ids, cases, by_id, online, RetrievalQuery, _fuse_hits, _select)
    show("all", m, s)
    print()

    if args.report:
        return

    if args.compare:
        compare_fusions(cases, by_id, online, RetrievalQuery, _fuse_hits, _select)
        return

    print("=== 网格搜索（在 train 上选参）===")
    results = []
    for params in grid():
        m, s = evaluate(train, cases, by_id, params, RetrievalQuery, _fuse_hits, _select)
        results.append((objective(m, s), params, m, s))
    results.sort(key=lambda x: x[0], reverse=True)

    print(f"共 {len(results)} 组参数。Top 10：\n")
    for score, params, m, s in results[:10]:
        print(
            f"  obj={score:.4f} | {params['fusion']:<8} k={params['rrf_k']:<3} "
            f"dw={params['dense_weight']:.1f}/sw={params['sparse_weight']:.1f} "
            f"名额={params['sparse_reserve']} 余弦下限={params['sparse_min_score']} "
            f"margin={params['score_margin']}"
        )
        show("  train", m, s)

    best = results[0][1]
    print("\n=== 最优参数 ===")
    print(json.dumps(best, ensure_ascii=False, indent=2))

    print("\n=== 复核（dev / all，未在选参时使用 dev）===")
    print("base = 标定前的 weighted 0.6/0.4、无稀疏名额；best = 网格选出的参数\n")
    for label, ids in (("dev", dev), ("all", all_ids)):
        m, s = evaluate(ids, cases, by_id, best, RetrievalQuery, _fuse_hits, _select)
        show("best " + label, m, s)
    for label, ids in (("dev", dev), ("all", all_ids)):
        m, s = evaluate(ids, cases, by_id, legacy, RetrievalQuery, _fuse_hits, _select)
        show("base " + label, m, s)

    # 名额与候选池的二次确认：固定最优融合参数，单独扫这两个维度
    print("\n=== 二次确认：候选池大小（固定最优融合参数）===")
    for cands, scands in product((8, 12, 20, 30), (8, 12, 20, 30)):
        p = dict(best, candidates=cands, sparse_candidates=scands)
        m, s = evaluate(all_ids, cases, by_id, p, RetrievalQuery, _fuse_hits, _select)
        print(f"  candidates={cands:<3} sparse_candidates={scands:<3} ", end="")
        show("", m, s)


if __name__ == "__main__":
    main()
