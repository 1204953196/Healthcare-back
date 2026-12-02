"""运行总览、缓存运维与审计查询用例。"""
from __future__ import annotations

import threading
import time
from typing import Protocol

from app.contexts.consultation.application.check_health import CheckHealth
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.documents import DocumentIndexer


class CacheAdmin(Protocol):
    """缓存运维端口，在 bootstrap 里由 CacheAdminAdapter 实现。"""

    def clear(self) -> int:
        ...

    def stats(self) -> dict:
        ...


class ViewRuntimeStatus:
    """运行总览。

    探活要连 Neo4j / MySQL / Milvus，逐项都要网络往返；管理页刷新时反复调用
    会把这笔开销叠加到每次点击上。这里只在 TTL 内复用上一次结果，索引重建后
    由 bootstrap 主动 invalidate，避免出现陈旧概览。
    """

    def __init__(
        self,
        check_health: CheckHealth,
        indexer: DocumentIndexer,
        cache_admin: CacheAdmin,
        ttl_seconds: float = 15.0,
    ) -> None:
        self._check_health = check_health
        self._indexer = indexer
        self._cache_admin = cache_admin
        self._ttl = max(0.0, float(ttl_seconds))
        self._cached: dict | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def execute(self) -> dict:
        now = time.monotonic()
        if self._cached is not None and now < self._expires_at:
            return dict(self._cached)

        report = self._check_health.execute()
        payload = {
            "health": report.to_dict(),
            "index": self._indexer.describe(),
            "cache": self._cache_admin.stats(),
        }
        with self._lock:
            self._cached = dict(payload)
            self._expires_at = time.monotonic() + self._ttl
        return payload

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None
            self._expires_at = 0.0


class ClearAnswerCache:
    def __init__(self, cache_admin: CacheAdmin, audit: AuditRepository) -> None:
        self._cache_admin = cache_admin
        self._audit = audit

    def execute(self, operator: str = "admin") -> dict:
        cleared = self._cache_admin.clear()
        self._audit.append("cache.clear", "cache", "", {"cleared": cleared}, operator)
        return {"cleared": cleared, **self._cache_admin.stats()}


class ListAuditLogs:
    def __init__(self, repository: AuditRepository) -> None:
        self._repository = repository

    def execute(self, limit: int = 50, action: str = "") -> list[dict]:
        return self._repository.list(limit=limit, action=action)
