"""缓存运维适配器：复用咨询侧的 AnswerCache 实现，不另起一套缓存。"""
from __future__ import annotations

from typing import Callable

from app.contexts.consultation.domain.port.cache import AnswerCache


class CacheAdminAdapter:
    def __init__(
        self,
        cache: AnswerCache | None,
        namespace_provider: Callable[[], str],
    ) -> None:
        self._cache = cache
        self._namespace_provider = namespace_provider

    def clear(self) -> int:
        if self._cache is None:
            return 0
        return self._cache.clear()

    def stats(self) -> dict:
        return {
            "enabled": self._cache is not None,
            "size": self._cache.size if self._cache is not None else 0,
            "namespace": self._namespace_provider(),
        }
