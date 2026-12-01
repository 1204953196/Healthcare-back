"""重复问题缓存测试（FR-028 / FR-029）。

用假 Redis 客户端验证适配器的编解码与 TTL，不需要在本机起 Redis。
真正的连库验证要靠一份能跑的 Redis——本机那份开了认证，
密码得在 .env 的 REDIS_PASSWORD 里配，配不上只会让缓存失效，问答照跑。
"""

from __future__ import annotations

import pytest

from app.config import RedisConfig
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.infrastructure.answer_cache_redis import KEY_PREFIX, RedisAnswerCache
from app.contexts.consultation.infrastructure.redis_client import RedisClient


class FakeRedisClient:
    """只实现缓存用到的那几个方法，顺便记下 TTL。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.last_ttl: int | None = None
        self.pings = 0

    def get(self, key: str) -> str | None:
        return self.store.get(key)

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self.store[key] = value
        self.last_ttl = ttl_seconds

    def ping(self) -> None:
        self.pings += 1


CONFIG = RedisConfig(host="127.0.0.1", port=6379, db=0, ttl_seconds=300)


def _cache() -> tuple[RedisAnswerCache, FakeRedisClient]:
    client = FakeRedisClient()
    return RedisAnswerCache(client, CONFIG), client


def _answer() -> CachedAnswer:
    return CachedAnswer(
        content="「感冒」可能出现的症状包括：咳嗽、鼻塞。",
        status=AnswerStatus.ANSWERED,
        reliability=Reliability.SUPPORTED,
        notice="",
        evidence=(
            Evidence(kind=EvidenceKind.GRAPH, title="咳嗽", summary="has_symptom", source="知识图谱/ai0923"),
            Evidence(kind=EvidenceKind.LITERATURE, title="某某研究（第 3 页）", summary="摘录", source="某某研究"),
        ),
    )


def test_put_then_get_round_trip():
    cache, _ = _cache()
    cache.put("感冒有什么症状", _answer())

    restored = cache.get("感冒有什么症状")

    assert restored is not None
    assert restored.content == "「感冒」可能出现的症状包括：咳嗽、鼻塞。"
    assert restored.reliability is Reliability.SUPPORTED
    assert len(restored.evidence) == 2
    assert restored.evidence[1].kind is EvidenceKind.LITERATURE  # 依据来源也要还原


def test_key_has_prefix_and_ttl_is_applied():
    cache, client = _cache()
    cache.put("感冒有什么症状", _answer())

    assert f"{KEY_PREFIX}感冒有什么症状" in client.store
    assert client.last_ttl == 300  # 用配置里的 TTL，不写死


def test_miss_returns_none():
    cache, _ = _cache()

    assert cache.get("没问过的问题") is None


def test_broken_payload_is_treated_as_miss():
    """缓存格式升级过的话，旧数据读不出来不能把问答搞挂。"""
    cache, client = _cache()
    client.store[f"{KEY_PREFIX}感冒"] = "{不是合法 json"

    assert cache.get("感冒") is None


def test_check_reports_alive():
    cache, client = _cache()

    status = cache.check()

    assert status.healthy
    assert client.pings == 1


def test_missing_prefix_would_break_shared_redis():
    """加前缀是为了跟别的业务共用同一个 Redis 时不撞键。"""
    cache, client = _cache()
    cache.put("感冒", _answer())

    assert all(key.startswith(KEY_PREFIX) for key in client.store)


# ------------------------------------------------------------------ 冷却
class BrokenRedisClient:
    """模拟连不上的 Redis：每次调用都抛异常，并记录被调了几次。"""

    def __init__(self) -> None:
        self.calls = 0

    def get(self, key: str) -> str | None:
        self.calls += 1
        raise ConnectionError("连不上")

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self.calls += 1
        raise ConnectionError("连不上")

    def ping(self) -> None:
        self.calls += 1
        raise ConnectionError("连不上")


def _broken_client(broken: BrokenRedisClient) -> RedisClient:
    """造一个「底层连接一定失败」的 RedisClient。"""

    class _Client(RedisClient):
        @property
        def client(self):
            return broken

    return _Client(CONFIG)


def test_broken_redis_does_not_break_question():
    """需求 12.4：缓存挂了问答照跑，读不到就是「没命中」。"""
    cache = RedisAnswerCache(_broken_client(BrokenRedisClient()), CONFIG)

    assert cache.get("感冒") is None
    cache.put("感冒", _answer())  # 不抛异常就算通过


def test_failures_are_not_retried_during_cooldown():
    """Redis 挂了不能在每个请求上都连一次、打一条日志，否则日志会被刷满。"""
    broken = BrokenRedisClient()
    client = _broken_client(broken)

    assert client.get("a") is None  # 第一次真去连了，失败
    assert client.get("b") is None  # 冷却期内直接返回
    assert client.get("c") is None

    assert broken.calls == 1  # 只尝试了一次


def test_ping_bypasses_cooldown_so_recovery_is_visible():
    """健康检查要能看到真实状态，不能被冷却期糊住。"""
    broken = BrokenRedisClient()
    client = _broken_client(broken)

    client.get("a")  # 触发冷却
    client.get("b")  # 走冷却，不再连

    with pytest.raises(ConnectionError):
        client.ping()

    assert broken.calls == 2  # get 一次 + ping 一次
