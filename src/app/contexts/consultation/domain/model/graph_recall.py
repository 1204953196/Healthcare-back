"""知识图谱召回结果——值对象。

向量召回返回的是「文献块」，图谱召回返回的是「经过结构化核验的关系事实」。
两者形态不同，不能硬塞进同一个列表里比较分数，所以图谱召回单独建模：

    subject   起点实体（例如「高血压」）
    relation  关系类型（例如 has_symptom）
    target    终点实体（例如「头晕」）
    score     本次召回的相关性（0~1），由意图匹配、实体置信度、方向、关系权重合成
    hops      从起点走几步到这里（1 = 直接邻居）

为什么不用 Evidence 直接当结果？因为 Evidence 只有 title/summary，回答组织阶段
需要知道「这条事实是不是结构化查询已经答过的」，靠 title 猜关系很容易出错。
把 subject / relation / target 显式带出来，去重和诊断才有可靠依据。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contexts.consultation.domain.model.evidence import Evidence


@dataclass(frozen=True)
class GraphRecallItem:
    """一条图谱召回事实。"""

    evidence: Evidence
    subject: str
    relation: str
    target: str
    score: float = 0.0
    hops: int = 1

    @property
    def key(self) -> tuple[str, str, str]:
        """同一对实体、同一条关系只保留一条。"""
        return (self.subject, self.relation, self.target)


@dataclass(frozen=True)
class GraphRecallTrace:
    """图谱召回过程记录。

    和向量检索的 trace 分开记：两边失败原因不同，混在一起排查时看不出
    是「没链接到实体」还是「向量库没命中」。
    """

    executed: bool = False
    reason: str = ""
    entities: tuple[str, ...] = ()
    candidates: int = 0
    elapsed_ms: int = 0
    degraded: bool = False
    mode: str = ""  # subgraph / path / subgraph+path / none
    hops: int = 0

    def as_dict(self) -> dict:
        return {
            "executed": self.executed,
            "reason": self.reason,
            "entities": list(self.entities),
            "candidates": self.candidates,
            "elapsed_ms": self.elapsed_ms,
            "degraded": self.degraded,
            "mode": self.mode,
            "hops": self.hops,
        }


@dataclass(frozen=True)
class GraphRecallResult:
    """一次图谱召回的产出。永不抛异常：失败写进 trace.degraded / reason。"""

    items: tuple[GraphRecallItem, ...] = ()
    trace: GraphRecallTrace = field(default_factory=GraphRecallTrace)

    def __bool__(self) -> bool:
        return bool(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def evidences(self) -> list[Evidence]:
        return [item.evidence for item in self.items]
