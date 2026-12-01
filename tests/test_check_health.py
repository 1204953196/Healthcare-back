"""健康检查用例的单元测试。

不连真库：用假探针把「正常 / 增强能力故障 / 硬依赖故障 / 探针自己炸了」
四种情况都走一遍。这也是分层带来的好处——测业务判断不需要起任何服务。
"""

from __future__ import annotations

from app.contexts.consultation.application.check_health import CheckHealth
from app.contexts.consultation.domain.port.health import DependencyStatus


class FakeProbe:
    """可编排结果的假探针。"""

    def __init__(self, name: str, healthy: bool, detail: str = "") -> None:
        self.name = name
        self._healthy = healthy
        self._detail = detail

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, self._healthy, self._detail)


class ExplodingProbe:
    """探自己就抛异常，用来验证「单点故障不拖垮整体」。"""

    name = "会炸的依赖"

    def check(self) -> DependencyStatus:
        raise RuntimeError("boom")


def _use_case(*probes) -> CheckHealth:
    return CheckHealth(
        probes,
        service="测试服务",
        version="0.0.1",
        env="test",
        required={"知识图谱(Neo4j)"},
    )


def test_all_healthy_is_ok():
    report = _use_case(FakeProbe("知识图谱(Neo4j)", True), FakeProbe("问答记录库(MySQL)", True)).execute()

    assert report.status == "ok"
    assert report.is_operational


def test_optional_dependency_down_is_degraded():
    report = _use_case(FakeProbe("知识图谱(Neo4j)", True), FakeProbe("问答记录库(MySQL)", False, "连接失败")).execute()

    assert report.status == "degraded"
    assert report.is_operational  # 缓存/落库坏了不影响回答


def test_required_dependency_down_is_down():
    report = _use_case(FakeProbe("知识图谱(Neo4j)", False, "连接失败"), FakeProbe("问答记录库(MySQL)", True)).execute()

    assert report.status == "down"
    assert not report.is_operational


def test_probe_exception_does_not_break_report():
    report = _use_case(FakeProbe("知识图谱(Neo4j)", True), ExplodingProbe()).execute()

    broken = {item.name: item for item in report.dependencies}
    assert broken["会炸的依赖"].healthy is False
    assert report.status == "degraded"  # 不是必需依赖，所以只降级
