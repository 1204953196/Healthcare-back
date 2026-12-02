"""熔断器测试：三态切换、半开只放一个探针、冷却到期恢复。

时钟是注入的，所以「等 60 秒」在测试里就是改一个数字。
"""

from __future__ import annotations

from app.contexts.consultation.infrastructure.circuit_breaker import CircuitBreaker


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _breaker(threshold: int = 3, cooldown: float = 60.0) -> tuple[CircuitBreaker, _Clock]:
    clock = _Clock()
    return CircuitBreaker(failure_threshold=threshold, cooldown_seconds=cooldown, clock=clock), clock


def _fail(breaker: CircuitBreaker, times: int) -> None:
    for _ in range(times):
        breaker.record_failure()


def test_closed_by_default():
    breaker, _ = _breaker()

    assert breaker.allow()
    assert not breaker.is_open


def test_opens_after_threshold_failures():
    breaker, _ = _breaker()

    _fail(breaker, 2)
    assert breaker.allow()  # 还没到阈值

    _fail(breaker, 1)
    assert not breaker.allow()
    assert breaker.is_open


def test_stays_open_during_cooldown_then_allows_one_probe():
    breaker, clock = _breaker()
    _fail(breaker, 3)

    clock.advance(59)
    assert not breaker.allow()

    clock.advance(1)
    assert breaker.allow()  # 冷却结束，放一个探针
    assert not breaker.allow()  # 探针还没回来，其余请求继续挡着


def test_probe_success_closes_the_circuit():
    breaker, clock = _breaker()
    _fail(breaker, 3)

    clock.advance(60)
    assert breaker.allow()
    breaker.record_success()

    assert not breaker.is_open
    assert breaker.allow()
    assert breaker.failures == 0


def test_probe_failure_restarts_the_cooldown():
    breaker, clock = _breaker()
    _fail(breaker, 3)

    clock.advance(60)
    assert breaker.allow()
    breaker.record_failure()

    assert breaker.is_open
    clock.advance(30)
    assert not breaker.allow()  # 重新计时，不能立刻再放
    clock.advance(30)
    assert breaker.allow()


def test_success_in_closed_state_keeps_it_closed():
    breaker, _ = _breaker()

    _fail(breaker, 2)
    breaker.record_success()
    _fail(breaker, 2)

    assert breaker.allow()  # 计数已清零，两次不够阈值


def test_reset_forces_recovery():
    breaker, _ = _breaker()
    _fail(breaker, 5)

    breaker.reset()

    assert not breaker.is_open
    assert breaker.allow()
