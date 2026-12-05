"""重复问题的进程内缓存（FR-028 / FR-029）。

替代原先的 RedisAnswerCache：**会话状态不放在这里，也不再依赖任何外部服务**。
会话由 ConversationRepository（MySQL / 进程内存）管理，本类只缓存「同一问题
的 RAG 计算产出」（CachedAnswer），用来避免不必要的重复计算。

三个约束：

1. 端口契约要求所有方法都不抛异常——缓存是增强能力，挂了只当没命中。
2. TTL 到点失效；条目数到上限后按插入顺序淘汰，避免长跑进程内存无限增长。
3. 用锁保护字典：FastAPI 线程池里同一个问题可能并发读写。

Key 由调用方给（问答用例已拼上「索引版本:提示词版本:模型名」命名空间），
这里只加前缀区分用途。多轮会话链路不走缓存，所以不存在「不同上下文串味」。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from app.config import CacheConfig
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.port.health import DependencyStatus

logger = logging.getLogger(__name__)

KEY_PREFIX = "qa:answer:"


@dataclass(frozen=True)
class _Entry:
    answer: CachedAnswer
    expires_at: float


class InMemoryAnswerCache:
    """进程内 TTL 缓存。构造只依赖本地配置，不建立任何网络连接。"""

    name = "缓存(进程内)"

    def __init__(self, config: CacheConfig | None = None) -> None:
        self._config = config or CacheConfig()
        self._ttl = max(1, int(self._config.ttl_seconds))
        self._max_entries = max(1, int(self._config.max_entries))
        self._store: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def configure(self, *, ttl_seconds: int | None = None, max_entries: int | None = None) -> None:
        """管理端修改缓存参数后立即生效；调用方负责清空旧缓存。"""
        if ttl_seconds is not None:
            self._ttl = max(1, int(ttl_seconds))
        if max_entries is not None:
            with self._lock:
                self._max_entries = max(1, int(max_entries))
                while len(self._store) > self._max_entries:
                    self._store.pop(next(iter(self._store)))

    def check(self) -> DependencyStatus:
        """健康检查：进程内缓存恒可用，明确写出「无外部依赖」。"""
        return DependencyStatus(self.name, True, "进程内缓存，无外部依赖")

    def get(self, question_text: str) -> CachedAnswer | None:
        key = self._key(question_text)
        try:
            with self._lock:
                entry = self._store.get(key)
                if entry is None:
                    return None
                if entry.expires_at <= time.monotonic():
                    self._store.pop(key, None)
                    return None
                return entry.answer
        except Exception:
            logger.exception("读取进程内缓存失败，按未命中处理")
            return None

    def put(self, question_text: str, answer: CachedAnswer) -> None:
        try:
            with self._lock:
                self._evict_expired()
                if len(self._store) >= self._max_entries:
                    # dict 保持插入顺序，最旧的先走
                    oldest = next(iter(self._store), None)
                    if oldest is not None:
                        self._store.pop(oldest, None)
                self._store[self._key(question_text)] = _Entry(
                    answer=answer, expires_at=time.monotonic() + self._ttl
                )
        except Exception:
            logger.exception("写入进程内缓存失败，已跳过")

    # ------------------------------------------------------------------ 工具
    def _evict_expired(self) -> None:
        now = time.monotonic()
        for key in [k for k, v in self._store.items() if v.expires_at <= now]:
            self._store.pop(key, None)

    @staticmethod
    def _key(question_text: str) -> str:
        return f"{KEY_PREFIX}{question_text}"

    def clear(self) -> int:
        """清空缓存。知识 / 索引变更后调用，失败只记日志不影响管理操作。"""
        try:
            with self._lock:
                count = len(self._store)
                self._store.clear()
                logger.info("进程内缓存已清空：%s 条", count)
                return count
        except Exception:
            logger.exception("清空进程内缓存失败，已跳过")
            return 0

    @property
    def size(self) -> int:
        """给测试 / 运维看当前条目数。"""
        with self._lock:
            return len(self._store)
