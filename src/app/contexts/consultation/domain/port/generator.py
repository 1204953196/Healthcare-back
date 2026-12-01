"""回答生成端口。

「把依据组织成一段通顺的话」是一种能力，和「查数据」分开：
    - 检索：必须准确，不能生成
    - 生成：可以说得更顺，但绝不能引入依据之外的事实

所以这里是独立端口，实现可以是 DeepSeek，也可以是别的模型，
甚至可以是「不生成」（返回 None，由上层用模板兜住）。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.evidence import Evidence
from app.contexts.consultation.domain.model.question import Question


class AnswerGeneratorPort(Protocol):
    name: str

    def generate(self, question: Question, evidences: list[Evidence], scene: str) -> str:
        """根据依据写一段回答。

        scene 是给人看的场景描述（例如「疾病—症状」），用来提示模型组织语言的重点。
        实现方必须在拿不到结果时抛异常，而不是返回空串——上层据此决定是否退回模板。
        """
        ...
