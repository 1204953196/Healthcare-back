"""健康检查端口。

需求 FR-030 要求「健康检查能反映问答服务是否处于正常工作状态」。
这里的抽象只描述「一个依赖能不能用」，不关心它是 Neo4j 还是 MySQL。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DependencyStatus:
    """单个外部依赖的健康状态。

    detail 只放简短原因（如「连接超时」），不放堆栈——它会进接口响应。
    """

    name: str
    healthy: bool
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "healthy": self.healthy, "detail": self.detail}


class HealthProbe(Protocol):
    """能自检的依赖。

    implementation 在 infrastructure，用例层只按这个协议逐个探活。
    """

    name: str

    def check(self) -> DependencyStatus:
        ...
