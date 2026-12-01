"""医学文献检索端口（RAG）。

对应需求 FR-021 ~ FR-023：开放式问题需要检索资料再作答，
并且要保留资料来源以便追溯。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.evidence import Evidence
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.health import DependencyStatus


class LiteraturePort(Protocol):
    name: str

    def check(self) -> DependencyStatus:
        ...

    def search(self, question: Question, min_score: float | None = None) -> list[Evidence]:
        """按语义检索文献片段。检索不到返回空列表。

        min_score 允许调用方临时收紧相关性门槛：图谱 + 文献混合作答时
        文献只是补充，门槛要比「只能靠文献」时更严。传 None 用配置里的默认值。
        """
        ...
