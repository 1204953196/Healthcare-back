"""知识图谱召回端口。

和 KnowledgeGraphPort 的区别：

    KnowledgeGraphPort.query(interpretation)
        已知「问谁、问什么」，直接查那个字段/那条关系，答案是精确的。
        它要求问题被完整理解，词典里没有的名字就查不到。

    GraphRecallPort.recall(question, interpretation)
        不要求问题被完整理解。先从问题里链接图谱实体，再围绕实体召回一小片
        子图（直接邻居、必要时两跳路径），按问题意图给关系打分，最后只保留
        最相关的一小撮事实。它解决的是「用户说人话、图谱只认标准名」的缺口。

两者不是替代关系：精确查询答得上时它仍是主体，召回负责补全和兜底。
实现方必须自己吞掉异常，把失败写进 GraphRecallTrace.degraded / reason——
图谱召回是增强能力，不能因为它挂掉就中断问答。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.graph_recall import GraphRecallResult
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.question import Question


class GraphRecallPort(Protocol):
    name: str

    def recall(
        self,
        question: Question,
        interpretation: Interpretation | None,
    ) -> GraphRecallResult:
        """围绕问题里的实体召回一片有界子图。查不到就返回空结果。"""
        ...
