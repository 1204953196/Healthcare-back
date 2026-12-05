"""知识图谱端口。

领域只说两件事：查（query）和探活（check）。
至于底层是 Neo4j、内存字典还是别的什么，都跟这一层无关。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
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

    def query_more(
        self, interpretation: Interpretation, *, offset: int = 0, limit: int = 100
    ) -> EvidenceBundle:
        """按同一意图继续翻页，供「查看更多」使用。

        query() 只回答「前 N 条是什么」，这里补上「第 N+1 条之后还有什么」。
        返回的 bundle 同样带 total，前端不用再单独问总数。
        """
        ...

    def producers_for_drugs(
        self, drug_names: list[str]
    ) -> dict[str, tuple[list[str], int]]:
        """可选能力：批量取「药名 → 生产厂商」，用于给「疾病→用药」答案补厂商。

        返回 {药名: (厂商名列表, 该药厂商总数)}。这是「锦上添花」的第二跳，
        没有厂商数据或图谱不支持该关系时返回空 dict，不影响主答案照常给出。
        编排层按实现方是否提供此方法来降级，未实现的知识源不会因此报错。
        """
        ...

    def rank_diseases(self, candidates: list[str], qa_type: QaType) -> list[str]:
        """可选能力：给候选疾病排序，供多步编排挑「第二步查得到」的那个病。

        为什么需要它：症状→疾病的候选是按名字排序的（为了翻页稳定），
        而字母序第一个往往是罕见病——Reiter 综合征、Turcot 综合征排在最前，
        它们既没有饮食数据，第二步查出来是空的，整条多步链路白跑一趟。

        qa_type 是「第二步要查什么」（宜吃 / 忌吃），实现方据此看哪种关系。
        排序口径：先看这一步要的关系有几条（查得到 > 查不到），
        再看这个病的资料全不全，最后按名字定序（结果稳定可复现）。

        返回排好的疾病名列表，只含 candidates 里的名字。
        不支持时返回空列表，编排层退回原顺序，不会因此报错。
        """
        ...
