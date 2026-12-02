"""重复问题缓存测试（FR-028 / FR-029）。

缓存已由 Redis 改为**进程内实现**：不连任何外部服务，也不存会话状态。
这里验证编解码等价物、TTL、条目上限、健康检查，以及「缓存异常不影响问答」。
会话本身的创建 / 延续 / 结束见 test_session_without_redis.py。
"""

from __future__ import annotations

from app.config import CacheConfig
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.infrastructure import answer_cache_memory as cache_module
from app.contexts.consultation.infrastructure.answer_cache_memory import (
    KEY_PREFIX,
    InMemoryAnswerCache,
)


def _answer() -> CachedAnswer:
    return CachedAnswer(
        content="「感冒」可能出现的症状包括：咳嗽、鼻塞。",
        status=AnswerStatus.ANSWERED,
        reliability=Reliability.SUPPORTED,
        notice="",
        evidence=(
            Evidence(kind=EvidenceKind.GRAPH, title="咳嗽", summary="has_symptom", source="知识图谱/health"),
            Evidence(kind=EvidenceKind.LITERATURE, title="某某研究（第 3 页）", summary="摘录", source="某某研究"),
        ),
    )


def _cache(**kwargs) -> InMemoryAnswerCache:
    return InMemoryAnswerCache(CacheConfig(**kwargs))


def test_put_then_get_round_trip():
    cache = _cache()
    cache.put("感冒有什么症状", _answer())

    restored = cache.get("感冒有什么症状")

    assert restored is not None
    assert restored.content == "「感冒」可能出现的症状包括：咳嗽、鼻塞。"
    assert restored.reliability is Reliability.SUPPORTED
    assert len(restored.evidence) == 2
    assert restored.evidence[1].kind is EvidenceKind.LITERATURE  # 依据来源也要还原


def test_key_has_prefix():
    cache = _cache()
    cache.put("感冒有什么症状", _answer())

    assert cache.size == 1
    assert cache.get(f"{KEY_PREFIX}感冒有什么症状") is None  # key 由用例给，不重复加前缀


def test_miss_returns_none():
    assert _cache().get("没问过的问题") is None


def test_check_reports_no_external_dependency():
    status = _cache().check()

    assert status.healthy
    assert "无外部依赖" in status.detail
    assert "Redis" not in status.detail


def test_ttl_expires(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(cache_module.time, "monotonic", lambda: clock["now"])
    cache = _cache(ttl_seconds=30)
    cache.put("感冒", _answer())

    assert cache.get("感冒") is not None
    clock["now"] = 131.0
    assert cache.get("感冒") is None
    assert cache.size == 0  # 过期条目顺手清掉


def test_max_entries_evicts_oldest():
    cache = _cache(max_entries=2)
    cache.put("问题1", _answer())
    cache.put("问题2", _answer())
    cache.put("问题3", _answer())

    assert cache.size == 2
    assert cache.get("问题1") is None
    assert cache.get("问题3") is not None


def test_put_never_raises_on_bad_payload():
    """端口契约：缓存写不进去只当没写，不能拖垮问答。"""
    cache = _cache()

    cache.put("问题", object())  # type: ignore[arg-type]

    assert cache.get("另一个问题") is None  # 缓存仍能正常读写，没被坏数据搞挂
    assert cache.get("问题") is not None
