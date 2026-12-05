"""问题理解结果（Interpretation）——值对象。

「理解一个问题」= 认出两个东西：
    1. 用户问的是哪个大健康对象（疾病？症状？食品？）—— 对象名
    2. 用户想知道关于它的什么（有哪些症状？怎么预防？）—— 问答类型

这两个对上了，问题就可以交给知识图谱去查了。对不上就走开放式问答。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType


@dataclass(frozen=True)
class Interpretation:
    """一次问题理解的产出。"""

    subject_object: HealthObject | None
    subject_name: str  # 识别出的具体实体名，例如「高血压」
    qa_type: QaType
    confidence: float = 0.0  # 0~1，低于阈值时上层会降低回答的可靠性等级
    # 「这句话问了两件事」时，除主问法之外还剩下的问法，按在句中出现的先后排列。
    # 例：「喷托维林氯化铵糖浆能治什么病，生产厂商都有谁」
    #     qa_type=药品—疾病、secondary=(药品—厂商,)
    # 不用 list 是为了保持值对象可哈希；绝大多数问题这里都是空元组。
    secondary_qa_types: tuple[QaType, ...] = ()

    @property
    def is_actionable(self) -> bool:
        """是否足以去查图谱：既要认出对象，也要认出意图。"""
        return bool(self.subject_name) and self.qa_type.is_fixed

    @property
    def is_compound(self) -> bool:
        """这句话是不是要求回答不止一件事。"""
        return bool(self.secondary_qa_types)

    @property
    def qa_types(self) -> tuple[QaType, ...]:
        """这句问话涉及的全部问法，主问法在前。"""
        return (self.qa_type, *self.secondary_qa_types)

    def with_qa_type(self, qa_type: QaType) -> "Interpretation":
        """换成另一种问法去查同一主语（供并列问句逐问查询用）。"""
        return replace(self, qa_type=qa_type, secondary_qa_types=())

    @classmethod
    def unrecognized(cls) -> "Interpretation":
        """什么都没认出来，走开放式问答。"""
        return cls(
            subject_object=None,
            subject_name="",
            qa_type=QaType.UNKNOWN,
            confidence=0.0,
        )
