"""缓存运维适配器：复用咨询侧的 AnswerCache 实现，不另起一套缓存。

TC-050 的缺口是「只清了单轮接口的答案缓存」：多轮主链路的 60 秒复用缓存
不在清理范围，清空后主链路仍可能复用旧结果。所以这里允许挂多个可清理层，
clear() 逐层调用并汇总条数。
"""
from __future__ import annotations

from typing import Callable, Iterable


class CacheAdminAdapter:
    def __init__(
        self,
        cache,
        namespace_provider: Callable[[], str],
        extra_layers: Iterable[object] | None = None,
    ) -> None:
        self._cache = cache
        self._namespace_provider = namespace_provider
        # 只要实现 clear_cache() 的都能挂进来（多轮复用缓存、检索缓存等）
        self._extra_layers = [
            layer for layer in (extra_layers or []) if callable(getattr(layer, "clear_cache", None))
        ]

    def clear(self) -> int:
        cleared = self._cache.clear() if self._cache is not None else 0
        for layer in self._extra_layers:
            try:
                cleared += int(layer.clear_cache() or 0)
            except Exception:
                # 某一层清不掉不能阻断其余层，更不能让管理操作失败（12.4）
                continue
        return cleared

    def stats(self) -> dict:
        size = self._cache.size if self._cache is not None else 0
        layer_sizes: dict[str, int] = {}
        for layer in self._extra_layers:
            stats = getattr(layer, "cache_stats", None)
            if not callable(stats):
                continue
            try:
                payload = stats() or {}
            except Exception:
                continue
            name = type(layer).__name__
            layer_sizes[name] = int(payload.get("size") or 0)
            size += layer_sizes[name]
        return {
            "enabled": self._cache is not None or bool(self._extra_layers),
            "size": size,
            "namespace": self._namespace_provider(),
            "layers": layer_sizes,
        }
