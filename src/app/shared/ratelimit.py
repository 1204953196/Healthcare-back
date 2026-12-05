"""进程内滑动窗口限流（TC-069）。

不引 Redis / 网关组件：当前是单进程部署，限流只需要挡住「短时间高频重试」
这类请求，进程内计数足够。多实例部署时按实例各自计数——真正的全局限流
属于部署层（网关 / 分布式计数器），不在这里假装实现。

两个语义写清楚：
    1. 窗口内计数达到上限才拒绝；被拒绝的请求不延长窗口（不会越试越久）。
    2. 可以按 key 清零（登录成功后把该 IP 的失败次数归零）。
"""
from __future__ import annotations

import threading
import time
from collections import deque

from app.shared.errors import AppError


class RateLimitExceededError(AppError):
    """请求过于频繁。"""

    code = "rate_limited"
    http_status = 429
    user_message = "操作过于频繁，请稍后再试。"


class ConsultTokenMissingError(AppError):
    """咨询侧要求访问令牌，但请求没带或带错。"""

    code = "consult_unauthorized"
    http_status = 401
    user_message = "缺少或无效的访问令牌，请联系管理员获取。"


class SlidingWindowLimiter:
    """按 key 计数的滑动窗口。线程安全，内存有界。"""

    def __init__(self, *, limit: int, window_seconds: float, max_keys: int = 4096) -> None:
        self._limit = max(0, int(limit))
        self._window = max(1.0, float(window_seconds))
        self._max_keys = max(64, int(max_keys))
        self._guard = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    @property
    def enabled(self) -> bool:
        return self._limit > 0

    def allow(self, key: str) -> bool:
        """记一次请求并判断是否放行。limit<=0 时恒放行。"""
        if not self.enabled:
            return True
        now = time.monotonic()
        with self._guard:
            bucket = self._hits.get(key)
            if bucket is None:
                if len(self._hits) >= self._max_keys:
                    self._drop_oldest_locked()
                bucket = deque()
                self._hits[key] = bucket
            cutoff = now - self._window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._limit:
                return False
            bucket.append(now)
            return True

    def reset(self, key: str) -> None:
        with self._guard:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._guard:
            self._hits.clear()

    def _drop_oldest_locked(self) -> None:
        # 最老插入的 key 不一定是「窗口最早」的，但这里只要控制内存上限，
        # 丢掉一个任意 key 就够；被丢的 key 相当于重新开始计数。
        try:
            self._hits.pop(next(iter(self._hits)))
        except StopIteration:
            pass
