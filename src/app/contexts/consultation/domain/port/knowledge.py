"""知识图谱端口。

领域只说两件事：查（query）和探活（check）。
至于底层是 Neo4j、内存字典还是别的什么，都跟这一层无关。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.port.health import DependencyStatus


class KnowledgeGraphPort(Protocol):
    name: str

    def check(self) -> DependencyStatus:
        """自己是死是活。"""
        ...

    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        """按理解结果查图谱，把命中的事实包装成依据。

        为什么返回 EvidenceBundle 而不是列表？因为查询一定会截断（一个科室能挂
        六百多个疾病），回答里要说清「还有多少没列出来」，就得把真实总数一起带回来。

        查不到就返回空 bundle——「查不到」是正常情况，不是异常。
        只有连接失败这类问题才允许抛异常，由用例层决定降级。
        """
        ...
