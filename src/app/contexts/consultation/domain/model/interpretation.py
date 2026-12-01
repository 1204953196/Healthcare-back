"""问题理解结果（Interpretation）——值对象。

「理解一个问题」= 认出两个东西：
    1. 用户问的是哪个大健康对象（疾病？症状？食品？）—— 对象名
    2. 用户想知道关于它的什么（有哪些症状？怎么预防？）—— 问答类型

这两个对上了，问题就可以交给知识图谱去查了。对不上就走开放式问答。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType


@dataclass(frozen=True)
class Interpretation:
    """一次问题理解的产出。"""

    subject_object: HealthObject | None
    subject_name: str  # 识别出的具体实体名，例如「高血压」
    qa_type: QaType
    confidence: float = 0.0  # 0~1，低于阈值时上层会降低回答的可靠性等级

    @property
    def is_actionable(self) -> bool:
        """是否足以去查图谱：既要认出对象，也要认出意图。"""
        return bool(self.subject_name) and self.qa_type.is_fixed

    @classmethod
    def unrecognized(cls) -> "Interpretation":
        """什么都没认出来，走开放式问答。"""
        return cls(
            subject_object=None,
            subject_name="",
            qa_type=QaType.UNKNOWN,
            confidence=0.0,
        )
