"""运行总览、缓存运维与审计查询用例。"""
from __future__ import annotations

import threading
import time
from typing import Callable, Protocol

from app.contexts.consultation.application.check_health import CheckHealth
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.documents import DocumentIndexer
from app.shared.logging import query_logs


class CacheAdmin(Protocol):
    """缓存运维端口，在 bootstrap 里由 CacheAdminAdapter 实现。"""

    def clear(self) -> int:
        ...

    def stats(self) -> dict:
        ...


class ModelAdmin(Protocol):
    """大模型运维端口。只读状态 + 手动恢复熔断。"""

    def status(self) -> dict:
        ...

    def reset_circuit(self) -> None:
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
        model_admin: ModelAdmin | None = None,
        ttl_seconds: float = 15.0,
    ) -> None:
        self._check_health = check_health
        self._indexer = indexer
        self._cache_admin = cache_admin
        self._model_admin = model_admin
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
            "model": self._model_status(),
        }
        with self._lock:
            self._cached = dict(payload)
            self._expires_at = time.monotonic() + self._ttl
        return payload

    def _model_status(self) -> dict:
        if self._model_admin is None:
            return {"configured": False, "model": "", "circuit_open": False, "failures": 0}
        try:
            return self._model_admin.status()
        except Exception:
            return {"configured": False, "model": "", "circuit_open": False, "failures": 0,
                    "detail": "无法读取模型状态"}

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None
            self._expires_at = 0.0


class ResetModelCircuit:
    """手动关闭模型熔断（换完密钥 / 确认模型已恢复后）。"""

    def __init__(self, model_admin: ModelAdmin | None, audit: AuditRepository) -> None:
        self._model_admin = model_admin
        self._audit = audit

    def execute(self, operator: str = "admin") -> dict:
        if self._model_admin is None:
            return {"reset": False, "detail": "未配置大模型"}
        self._model_admin.reset_circuit()
        self._audit.append("model.reset", "model", "", {"reset": True}, operator)
        return {"reset": True, **self._model_admin.status()}


class ListRuntimeLogs:
    """管理端运行日志查询。读的是进程内环形缓冲，不碰磁盘。"""

    def execute(
        self, *, level: str = "", keyword: str = "", limit: int = 100, offset: int = 0
    ) -> dict:
        return query_logs(level=level, keyword=keyword, limit=limit, offset=offset)




class ClearAnswerCache:
    def __init__(
        self,
        cache_admin: CacheAdmin,
        audit: AuditRepository,
        on_cleared: Callable[[], None] | None = None,
    ) -> None:
        self._cache_admin = cache_admin
        self._audit = audit
        # 运行总览对 cache.size 做了 TTL 缓存；清空后必须主动失效，否则管理页
        # 紧接着刷新拿到的仍是旧条数（TC-050 同类的缓存一致性缺口）。
        self._on_cleared = on_cleared

    def execute(self, operator: str = "admin") -> dict:
        cleared = self._cache_admin.clear()
        self._audit.append("cache.clear", "cache", "", {"cleared": cleared}, operator)
        self._notify_cleared()
        return {"cleared": cleared, **self._cache_admin.stats()}

    def _notify_cleared(self) -> None:
        if self._on_cleared is None:
            return
        try:
            self._on_cleared()
        except Exception:
            # 运行状态缓存失效失败不能阻断缓存清理（12.4）
            pass


class ListAuditLogs:
    def __init__(self, repository: AuditRepository) -> None:
        self._repository = repository

    def execute(
        self,
        limit: int = 50,
        action: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[dict]:
        try:
            return self._repository.list(
                limit=limit, action=action, keyword=keyword, offset=offset
            )
        except TypeError:
            # 测试替身 / 旧仓储：退化为原有只按动作筛选的语义。
            return self._repository.list(limit=limit, action=action)

    def count(self, action: str = "", keyword: str = "") -> int:
        counter = getattr(self._repository, "count", None)
        if counter is None:
            return 0
        try:
            return int(counter(action=action, keyword=keyword))
        except TypeError:
            return 0
