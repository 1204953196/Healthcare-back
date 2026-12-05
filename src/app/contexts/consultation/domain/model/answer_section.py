"""一句话问了两件事时，其中一问的作答材料（AnswerSection）——值对象。

管道对「并列问句」是逐问查图谱的：每个问法各拿到一份依据，各自可能为空。
把它们放在一个列表里，作答层就能一问一段地写，而不是把两问的依据混成一坨
——混在一起时，唯一能区分「这四条是厂商、那三条是疾病」的信息只剩关系的英文名，
模板和模型都得靠猜。

为什么需要这个类型：`EvidenceBundle` 只说「有哪些依据」，说不了「这些依据在回答
哪一问」。缺了这层对应关系，某一问查空时，回答里就只剩另一问，用户以为我们漏答。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.qa_type import QaType


@dataclass(frozen=True)
class AnswerSection:
    """并列问句中的一问：问法 + 这一问查到的依据（可能为空）。"""

    qa_type: QaType
    evidence: EvidenceBundle = field(default_factory=EvidenceBundle)

    @property
    def answered(self) -> bool:
        """这一问有没有依据可答。空依据不等于出错，可能只是知识库没收录。"""
        return bool(self.evidence)
