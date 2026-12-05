"""缓存的回答（CachedAnswer）——值对象。

缓存里存的不是整条 Answer，而只是「这次计算的产出」：
回答内容、状态、可靠性、提示、依据。

为什么不直接缓存 Answer？因为 Answer 是带 id 的业务记录。
复用计算可以，复用同一条记录不行——否则第二位咨询人员问同样的问题，
历史里就查不到他这次提问了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.evidence import Evidence

if TYPE_CHECKING:
    from app.contexts.consultation.domain.model.answer import Answer


@dataclass(frozen=True)
class CachedAnswer:
    content: str
    status: AnswerStatus
    reliability: Reliability
    notice: str = ""
    evidence: tuple[Evidence, ...] = ()
    # 图谱命中总数。缓存命中时也要能提示「另有 N 项未列出」，否则同一问题
    # 第一次答得完整、第二次（命中缓存）反而把提示吞掉了。
    evidence_total: int | None = None
    # RAG 观测字段跟着缓存走：命中缓存时也要能回答「这次检索命中了什么」
    trace: dict = field(default_factory=dict)
    grounding: dict = field(default_factory=dict)
    used_model: bool = False

    @classmethod
    def from_answer(cls, answer: "Answer") -> "CachedAnswer":
        return cls(
            content=answer.content,
            status=answer.status,
            reliability=answer.reliability,
            notice=answer.notice,
            evidence=tuple(answer.evidence.items),
            evidence_total=answer.evidence.total,
            trace=dict(answer.rag_trace),
            grounding=dict(answer.grounding),
            used_model=answer.used_model,
        )
