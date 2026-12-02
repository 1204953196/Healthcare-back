"""回答生成端口。

「把依据组织成一段通顺的话」是一种能力，和「查数据」分开：
    - 检索：必须准确，不能生成
    - 生成：可以说得更顺，但绝不能引入依据之外的事实

所以这里是独立端口，实现可以是 DeepSeek，也可以是别的模型，
甚至可以是「不生成」（返回 None，由上层用模板兜住）。
"""

from __future__ import annotations

from typing import Iterator, Protocol

from app.contexts.consultation.domain.model.evidence import Evidence
from app.contexts.consultation.domain.model.question import Question


class GenerationUnavailable(RuntimeError):
    """生成能力当前不可用，且这次调用根本没有发出去。

    和「调用失败」区分开：失败要打堆栈去查，不可用是已知状态
    （例如熔断中），上层照常退回模板即可，不必每个请求刷一遍堆栈。
    """


class AnswerGeneratorPort(Protocol):
    name: str

    def generate(self, question: Question, evidences: list[Evidence], scene: str) -> str:
        """根据依据写一段回答。

        scene 是给人看的场景描述（例如「疾病—症状」），用来提示模型组织语言的重点。
        实现方必须在拿不到结果时抛异常，而不是返回空串——上层据此决定是否退回模板。
        """
        ...


class ConversationalGeneratorPort(Protocol):
    """会「边写边吐」、并且能看懂上文的生成器。

    单列一个协议而不是往上面那个里加方法，是因为这两项能力不是所有实现都具备：
    模板兜底、假实现、别的模型适配器都可能只支持一次性返回。上层用鸭子类型判断
    （getattr 看有没有 stream），有就流式、没有就退回「整段算完再一次推送」——
    用户看到的差别只是首字延迟，不是功能缺失。
    """

    name: str

    def stream(
        self,
        question: Question,
        evidences: list[Evidence],
        scene: str,
        history: tuple[tuple[str, str], ...] = (),
    ) -> Iterator[str]:
        """逐段产出正文。实现方必须在失败时抛异常，且已产出的片段不可撤回。"""
        ...

    def generate_with_history(
        self,
        question: Question,
        evidences: list[Evidence],
        scene: str,
        history: tuple[tuple[str, str], ...] = (),
    ) -> str:
        """带上文的一次性生成，语义同 generate。"""
        ...
