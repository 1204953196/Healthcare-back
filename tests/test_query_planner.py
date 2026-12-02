"""查询改写测试。

检索质量有一半在提问这一侧：用户写口语，知识库写陈述句。
改写不调模型，所以这里可以把每条规则都钉住。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.service.query_planner import QueryPlanner


def _interpretation(qa_type: QaType = QaType.DISEASE_SYMPTOM, name: str = "感冒") -> Interpretation:
    return Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name=name,
        qa_type=qa_type,
        confidence=1.0,
    )


def test_query_carries_entity_and_intent_terms():
    """改写后的检索串要同时带上实体与意图同义词。"""
    query = QueryPlanner().plan(Question("感冒有什么症状"), _interpretation(), top_k=4)

    assert "感冒" in query.text
    assert "症状" in query.text
    assert "临床表现" in query.text  # 同义词扩展
    assert query.terms and "感冒" in query.terms


def test_query_strips_colloquial_shell():
    """口语外壳去掉，但不该把信息一起删掉。"""
    query = QueryPlanner().plan(Question("请问感冒了平时要注意点啥？"), _interpretation(), top_k=4)

    assert "请问" not in query.text
    assert "？" not in query.text
    assert "感冒" in query.text


def test_query_keeps_original_for_logging():
    query = QueryPlanner().plan(Question("感冒有什么症状"), _interpretation(), top_k=4)

    assert query.original == "感冒有什么症状"


def test_unrecognized_question_still_produces_a_query():
    """什么都认不出来时，至少能把原问题清洗后送去检索。"""
    query = QueryPlanner().plan(Question("最近总是睡不好"), None, top_k=4)

    assert query.text
    assert "睡" in query.text
    assert query.terms == ()


def test_min_score_is_passed_through():
    """门槛由管道决定，规划器只负责带过去。"""
    query = QueryPlanner().plan(Question("感冒有什么症状"), _interpretation(), top_k=4, min_score=0.6)

    assert query.min_score == 0.6
    assert query.top_k == 4
