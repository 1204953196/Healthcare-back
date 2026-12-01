"""用例：系统健康检查（FR-030）。

判定规则刻意分成三档，因为「能不能回答」和「是不是全绿」不是一回事：

    ok        全部依赖正常
    degraded  必需依赖正常，增强能力（缓存 / 文献）有故障——仍能回答问题
    down      必需依赖（知识图谱）不可用——问答主链路无法工作
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

from app.contexts.consultation.domain.port.health import DependencyStatus, HealthProbe

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HealthReport:
    service: str
    version: str
    env: str
    status: str
    dependencies: list[DependencyStatus]

    @property
    def is_operational(self) -> bool:
        """只要不是 down，就还能对外提供服务。"""
        return self.status != "down"

    def to_dict(self) -> dict:
        return {
            "service": self.service,
            "version": self.version,
            "env": self.env,
            "status": self.status,
            "dependencies": [item.to_dict() for item in self.dependencies],
        }


class CheckHealth:
    def __init__(
        self,
        probes: Sequence[HealthProbe],
        *,
        service: str,
        version: str,
        env: str,
        required: set[str] | None = None,
    ) -> None:
        self._probes = list(probes)
        self._service = service
        self._version = version
        self._env = env
        # 没显式指定时，把知识图谱当作唯一必需依赖
        self._required = required or {"知识图谱(Neo4j)"}

    def execute(self) -> HealthReport:
        results = [self._check_one(probe) for probe in self._probes]

        # 只统计「已接入」的探针，未配置的不算故障
        broken = [item for item in results if not item.healthy]
        required_broken = [item for item in broken if item.name in self._required]

        if required_broken:
            status = "down"
        elif broken:
            status = "degraded"
        else:
            status = "ok"

        report = HealthReport(
            service=self._service,
            version=self._version,
            env=self._env,
            status=status,
            dependencies=results,
        )
        if status != "ok":
            logger.warning("健康检查结果：%s，异常依赖：%s", status, [i.name for i in broken])
        return report

    @staticmethod
    def _check_one(probe: HealthProbe) -> DependencyStatus:
        """单个探针失败不能拖垮整次检查。"""
        try:
            return probe.check()
        except Exception as exc:  # 探针自己没兜住的情况
            logger.exception("探针 %s 执行异常", getattr(probe, "name", "unknown"))
            return DependencyStatus(getattr(probe, "name", "unknown"), False, f"检查失败：{type(exc).__name__}")
