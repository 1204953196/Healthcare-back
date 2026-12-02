"""回答组织与可靠性判定测试。"""

from __future__ import annotations

from app.contexts.consultation.domain.model.answer import Reliability
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer


def _interpretation(qa_type: QaType, name: str, confidence: float = 1.0) -> Interpretation:
    return Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name=name,
        qa_type=qa_type,
        confidence=confidence,
    )


def _evidence(*names: str) -> EvidenceBundle:
    return EvidenceBundle(
        items=[Evidence(kind=EvidenceKind.GRAPH, title=name, source="测试") for name in names]
    )


def test_list_answer_joins_names():
    composed = AnswerComposer().compose(
        _interpretation(QaType.DISEASE_SYMPTOM, "感冒"),
        _evidence("头痛", "咳嗽", "鼻塞"),
    )

    assert composed.reliability is Reliability.SUPPORTED
    assert "感冒" in composed.content
    assert "头痛、咳嗽、鼻塞" in composed.content


def test_drug_answer_carries_health_boundary_hint():
    composed = AnswerComposer().compose(
        _interpretation(QaType.DISEASE_DRUG, "感冒"),
        _evidence("复方氨酚烷胺片"),
    )

    assert "不构成诊断或用药建议" in composed.content


def test_text_answer_uses_summary():
    evidence = EvidenceBundle(
        items=[
            Evidence(
                kind=EvidenceKind.GRAPH,
                title="感冒 · 病因",
                summary="多由病毒感染引起。",
            )
        ]
    )
    composed = AnswerComposer().compose(_interpretation(QaType.DISEASE_CAUSE, "感冒"), evidence)

    assert "多由病毒感染引起" in composed.content


def test_empty_evidence_marks_insufficient():
    composed = AnswerComposer().compose(_interpretation(QaType.DISEASE_SYMPTOM, "感冒"), EvidenceBundle())

    assert composed.reliability is Reliability.INSUFFICIENT
    assert composed.notice  # 必须给出提示，不能默默返回空话


def test_low_confidence_marks_partial():
    composed = AnswerComposer().compose(
        _interpretation(QaType.DISEASE_DESC, "高血压", confidence=0.5),
        _evidence("高血压"),
    )

    assert composed.reliability is Reliability.PARTIAL
    assert "不够明确" in composed.notice


def test_default_intent_also_marks_partial():
    """回归：门槛曾经等于默认置信度（0.8），这句提示永远出不来。

    分类器只有两档：1.0（听清了）和 0.8（套默认问法）。
    门槛必须严格大于 0.8，否则「按最可能的意思作答」在线上是死代码。
    """
    composed = AnswerComposer().compose(
        _interpretation(QaType.DISEASE_DESC, "高血压", confidence=0.8),
        _evidence("高血压"),
    )

    assert composed.reliability is Reliability.PARTIAL
    assert "不够明确" in composed.notice


def test_explicit_intent_stays_supported():
    composed = AnswerComposer().compose(
        _interpretation(QaType.DISEASE_DESC, "高血压", confidence=1.0),
        _evidence("高血压"),
    )

    assert composed.reliability is Reliability.SUPPORTED
    assert composed.notice == ""
