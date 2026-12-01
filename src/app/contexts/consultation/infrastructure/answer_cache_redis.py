"""重复问题的 Redis 缓存（FR-028 / FR-029）。

Key 用问题原文，加前缀区分用途；TTL 由配置给（默认 5 分钟）。
Redis 挂了不报错——RedisClient 内部已经把异常吞掉了。
"""

from __future__ import annotations

import json
import logging

from app.config import RedisConfig
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.redis_client import RedisClient

logger = logging.getLogger(__name__)

KEY_PREFIX = "qa:answer:"


class RedisAnswerCache:
    name = "缓存(Redis)"

    def __init__(self, client: RedisClient, config: RedisConfig) -> None:
        self._client = client
        self._ttl = config.ttl_seconds

    def check(self) -> DependencyStatus:
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            return DependencyStatus(self.name, False, f"连接失败：{type(exc).__name__}")

    def get(self, question_text: str) -> CachedAnswer | None:
        raw = self._client.get(self._key(question_text))
        if not raw:
            return None
        try:
            return self._decode(raw)
        except (ValueError, KeyError):
            # 缓存格式变过（比如升级了字段），当没命中处理
            logger.warning("缓存内容无法解析，已忽略")
            return None

    def put(self, question_text: str, answer: CachedAnswer) -> None:
        try:
            payload = json.dumps(self._encode(answer), ensure_ascii=False)
        except (TypeError, ValueError):
            logger.warning("回答无法序列化，跳过缓存")
            return
        self._client.set(self._key(question_text), payload, self._ttl)

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _key(question_text: str) -> str:
        return f"{KEY_PREFIX}{question_text}"

    @staticmethod
    def _encode(answer: CachedAnswer) -> dict:
        return {
            "content": answer.content,
            "status": answer.status.value,
            "reliability": answer.reliability.value,
            "notice": answer.notice,
            "evidence": [
                {"kind": item.kind.value, "title": item.title, "summary": item.summary, "source": item.source}
                for item in answer.evidence
            ],
        }

    @staticmethod
    def _decode(raw: str) -> CachedAnswer:
        data = json.loads(raw)
        return CachedAnswer(
            content=data["content"],
            status=AnswerStatus(data["status"]),
            reliability=Reliability(data["reliability"]),
            notice=data.get("notice", ""),
            evidence=tuple(
                Evidence(
                    kind=EvidenceKind(item.get("kind", EvidenceKind.GRAPH.value)),
                    title=item.get("title", ""),
                    summary=item.get("summary", ""),
                    source=item.get("source", ""),
                )
                for item in data.get("evidence", [])
            ),
        )
