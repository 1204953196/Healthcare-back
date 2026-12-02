"""大模型调用的熔断器。

为什么需要它：模型挂掉时，每个请求都要等满 20 秒超时才退回模板。
一问一答的接口被拖成 20 秒，并发一上来线程全堆在等模型上——
「失败能回退」并不等于「失败没代价」。

策略（经典三态，进程内单实例）：
    关闭    正常调用。连续失败到阈值就打开
    打开    一律不发起调用，直接抛 CircuitOpenError，上层立刻走模板
    半开    冷却时间到了，放**一个**请求去试探；成功就恢复，失败重新计时

计数只在进程内存里，不跨实例——多副本部署时每个副本各自熔断，
这比引入外部共享状态简单，也不会因为共享状态本身故障而误伤问答。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

# 被熔断挡下的调用。继承 RuntimeError，上层按「生成失败」统一处理即可。
class CircuitOpenError(RuntimeError):
    """熔断打开，本次调用没有发出去。"""


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False

    # ------------------------------------------------------------------ 判定
    def allow(self) -> bool:
        """这次要不要真的发请求。半开状态下只放一个探针，避免恢复瞬间又被压垮。"""
        with self._lock:
            if self._opened_at is None:
                return True
            if self._probing:
                return False
            if self._clock() - self._opened_at < self._cooldown:
                return False

            self._probing = True
            return True

    # ------------------------------------------------------------------ 记账
    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    def record_failure(self) -> None:
        with self._lock:
            was_probing = self._probing
            self._probing = False
            self._failures += 1

            # 探针失败：认定还没恢复，冷却重新计时（不累加计数，避免探针把阈值撑爆）
            if was_probing or self._failures >= self._threshold:
                self._opened_at = self._clock()

    def reset(self) -> None:
        """运维手动恢复用（例如换完密钥之后）。"""
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    # ------------------------------------------------------------------ 观测
    @property
    def is_open(self) -> bool:
        """当前是否处于「不发起调用」的状态。半开探针期间也算打开。"""
        with self._lock:
            if self._opened_at is None:
                return False
            if self._probing:
                return True
            return self._clock() - self._opened_at < self._cooldown

    @property
    def failures(self) -> int:
        with self._lock:
            return self._failures
