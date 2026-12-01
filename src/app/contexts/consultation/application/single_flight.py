"""应用层：同一问题的并发请求，只让一个去真算（single-flight）。

为什么需要它？缓存能挡住「先后到来」的重复问题，挡不住「同时到来」的——
一个热门问题在缓存还没写进去的那几百毫秒里被重复提交，每个请求都会去查图谱、
跑向量检索、调模型。这正是需求 G-08 说的「避免不必要的重复计算」。

做法很朴素：一个字典记「哪些问题正在算」，后到的请求挂在上面等结果，
算完一起拿走。

两个刻意保留的取舍：

1. **只共享计算结果，不共享问答记录。**
   三个咨询人员同时问同一句话，回答内容可以一样，但每次提问都得各留一条记录、
   各有一个 answer_id（否则审计追不到人）。所以共享的是 CachedAnswer，
   而不是 Answer。

2. **领跑的请求挂了，等待的请求自己再算一遍。**
   跟着挂掉会放大故障：一个偶发超时变成三个用户同时看到「服务不可用」。
   宁可多算一次，也要让多数请求能自己成功。

局限说明：这是**进程内**的去重。多实例部署时，各实例各管自己那份，
真正跨实例去重要靠 Redis 分布式锁——那属于缓存层的活，不在这个类里做。
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 等待方最多等这么久。超过就自己去算，免得一个慢请求把所有并发都拖住
DEFAULT_WAIT_SECONDS = 30.0


class _Pending(Generic[T]):
    """一次正在进行的计算。等待方靠 done 这个事件被唤醒。"""

    __slots__ = ("done", "result", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: T | None = None
        self.error: BaseException | None = None


class SingleFlight(Generic[T]):
    """同键并发合并。"""

    def __init__(self, wait_seconds: float = DEFAULT_WAIT_SECONDS) -> None:
        self._wait_seconds = wait_seconds
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending[T]] = {}

    @property
    def in_flight(self) -> int:
        """当前正在算的键数量。给测试和监控用。"""
        return len(self._pending)

    def do(self, key: str, factory: Callable[[], T]) -> T:
        """执行 factory；同 key 并发时只有一个真正执行。"""
        with self._lock:
            pending = self._pending.get(key)
            is_leader = pending is None
            if is_leader:
                pending = _Pending()
                self._pending[key] = pending

        if not is_leader:
            return self._follow(key, pending, factory)

        return self._lead(key, pending, factory)

    # ------------------------------------------------------------------ 内部
    def _lead(self, key: str, pending: _Pending[T], factory: Callable[[], T]) -> T:
        try:
            pending.result = factory()
            return pending.result
        except BaseException as exc:  # 记下来，等待方据此决定自己重算
            pending.error = exc
            raise
        finally:
            with self._lock:
                self._pending.pop(key, None)
            pending.done.set()  # 先摘牌再唤醒，避免新来的请求拿到已结束的这次

    def _follow(self, key: str, pending: _Pending[T], factory: Callable[[], T]) -> T:
        if not pending.done.wait(self._wait_seconds):
            logger.warning("等待同一问题的结果超时（%.0fs），改由本请求自己计算：%s", self._wait_seconds, key)
            return factory()

        if pending.error is not None or pending.result is None:
            # 领跑者失败了，自己再试一次，别把别人的失败转嫁给这个用户
            logger.info("同一问题的前一次计算失败，本次自行重算：%s", key)
            return factory()

        return pending.result
