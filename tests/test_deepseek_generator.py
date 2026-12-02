"""大模型适配器测试：依据格式、熔断。

不连真实模型——这里要验的是「给模型看什么」和「模型挂了之后系统怎么反应」，
两件事都能用假客户端测透。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config import LLMConfig
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.generator import GenerationUnavailable
from app.contexts.consultation.infrastructure.circuit_breaker import CircuitBreaker
from app.contexts.consultation.infrastructure.deepseek_generator import DeepSeekGenerator


# --------------------------------------------------------------- 假客户端
class _FakeClient:
    """模仿 openai SDK 的调用链：client.chat.completions.create(...)"""

    def __init__(self, text: str = "模型改写后的回答。", error: Exception | None = None) -> None:
        self.calls = 0
        self.text = text
        self.error = error
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.text))])


def _generator(client: _FakeClient, breaker: CircuitBreaker | None = None) -> DeepSeekGenerator:
    generator = DeepSeekGenerator(
        LLMConfig(base_url="https://api.deepseek.com", model="deepseek-chat", api_key="sk-test"),
        breaker=breaker,
    )
    generator._client = client  # 跳过真正的 SDK 构造
    return generator


def _evidences() -> list[Evidence]:
    # 图谱列表型依据的真实形状：title 是实体名，summary 是关系名
    return [
        Evidence(kind=EvidenceKind.GRAPH, title="咳嗽", summary="has_symptom", source="知识图谱/health"),
        Evidence(kind=EvidenceKind.GRAPH, title="鼻塞", summary="has_symptom", source="知识图谱/health"),
    ]


# --------------------------------------------------------------- 依据格式
def test_graph_list_reference_keeps_entity_names():
    """回归：参考资料不能只剩关系名。

    曾经取「summary 优先」，二十条症状发给模型的全是 has_symptom，
    实体名一个都到不了模型面前。
    """
    references = DeepSeekGenerator._format_references(_evidences())

    assert "咳嗽" in references
    assert "鼻塞" in references
    assert "知识图谱/health" in references


def test_property_reference_keeps_the_text():
    """属性型依据的 summary 就是正文，不能被丢掉。"""
    evidences = [
        Evidence(
            kind=EvidenceKind.GRAPH,
            title="感冒 · 病因",
            summary="多由病毒感染引起。",
            source="知识图谱/health",
        )
    ]

    references = DeepSeekGenerator._format_references(evidences)

    assert "多由病毒感染引起" in references
    assert references.startswith("[1]")


# --------------------------------------------------------------- 熔断
def test_no_evidence_never_reaches_the_model():
    """没有依据就不生成——这是「不虚构」的第一道闸。"""
    client = _FakeClient()
    generator = _generator(client)

    with pytest.raises(ValueError):
        generator.generate(Question("今天天气怎么样"), [], "开放式咨询")

    assert client.calls == 0
    assert not generator.circuit_open


def test_breaker_opens_after_consecutive_failures():
    client = _FakeClient(error=TimeoutError("模型超时"))
    generator = _generator(client)

    for _ in range(3):
        with pytest.raises(TimeoutError):
            generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")

    assert generator.circuit_open
    assert client.calls == 3  # 三次真失败

    # 第四次不再发请求，直接告知不可用
    with pytest.raises(GenerationUnavailable):
        generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")

    assert client.calls == 3


def test_success_resets_failure_count():
    """偶发失败不该累积到熔断——中间成功过一次就从头计数。"""
    now = [0.0]
    breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=60, clock=lambda: now[0])
    client = _FakeClient()
    generator = _generator(client, breaker)

    client.error = TimeoutError("第一次超时")
    with pytest.raises(TimeoutError):
        generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")

    client.error = None
    generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")

    client.error = TimeoutError("又超时")
    for _ in range(2):
        with pytest.raises(TimeoutError):
            generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")

    assert not generator.circuit_open  # 2 次（不是 3 次）
    client.error = None
    assert generator.generate(Question("感冒有什么症状"), _evidences(), "疾病—症状")
