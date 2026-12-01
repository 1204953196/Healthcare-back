"""问题理解测试。

用的是「假词典」——几条真实图谱里的名字就够验证规则了，
不需要起 Neo4j。这正是把分类逻辑放进领域层换来的好处。
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier


class FakeDictionaryPort:
    def __init__(self, dictionary: EntityDictionary) -> None:
        self._dictionary = dictionary

    def load(self) -> EntityDictionary:
        return self._dictionary


DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DISEASE: ("感冒", "高血压", "高血压性肾病"),
        HealthObject.SYMPTOM: ("咳嗽", "头晕"),
        HealthObject.DRUG: ("阿莫西林",),
        HealthObject.FOOD: ("小米", "山药"),
        HealthObject.CHECK: ("血常规",),
    }
)


@pytest.fixture
def classify():
    classifier = QuestionClassifier(FakeDictionaryPort(DICTIONARY))
    return lambda text: classifier.classify(Question(text=text))


@pytest.mark.parametrize(
    ("text", "expected_type", "expected_subject"),
    [
        ("感冒有什么症状？", QaType.DISEASE_SYMPTOM, "感冒"),
        ("感冒不能吃什么", QaType.DISEASE_NO_EAT, "感冒"),
        ("感冒吃什么好", QaType.DISEASE_DO_EAT, "感冒"),
        ("感冒需要做什么检查", QaType.DISEASE_CHECK, "感冒"),
        ("高血压的病因是什么", QaType.DISEASE_CAUSE, "高血压"),
        ("高血压怎么预防", QaType.DISEASE_PREVENT, "高血压"),
        ("高血压要治疗多久", QaType.DISEASE_CURE_LASTTIME, "高血压"),
        ("高血压会有什么并发症", QaType.DISEASE_ACOMPANY, "高血压"),
    ],
)
def test_disease_intents(classify, text, expected_type, expected_subject):
    result = classify(text)

    assert result.qa_type is expected_type
    assert result.subject_name == expected_subject
    assert result.confidence == pytest.approx(1.0)


def test_drug_question_beats_eat_question(classify):
    """「吃什么药」里包含「吃什么」，判定顺序错了就会答成饮食。"""
    result = classify("感冒吃什么药")

    assert result.qa_type is QaType.DISEASE_DRUG
    assert result.subject_object is HealthObject.DISEASE


def test_symptom_only_defaults_to_reverse_lookup(classify):
    """业务规则 10.2：只给症状时，优先给「症状→疾病」。"""
    result = classify("咳嗽可能是什么疾病")

    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE
    assert result.subject_name == "咳嗽"


def test_disease_only_defaults_to_description(classify):
    """业务规则 10.2：只给疾病名时，优先给描述。"""
    result = classify("高血压")

    assert result.qa_type is QaType.DISEASE_DESC
    assert result.confidence == pytest.approx(0.8)


def test_food_limit_detected(classify):
    result = classify("小米不能吃吗")

    assert result.qa_type is QaType.FOOD_LIMIT_DISEASE
    assert result.subject_object is HealthObject.FOOD


def test_food_without_negative_defaults_to_recommend(classify):
    result = classify("小米")

    assert result.qa_type is QaType.FOOD_RECOMMEND_DISEASE


def test_unknown_question_returns_unrecognized(classify):
    result = classify("今天天气怎么样")

    assert result.qa_type is QaType.UNKNOWN
    assert not result.is_actionable


def test_longest_entity_name_wins(classify):
    """「高血压性肾病」不能被截成「高血压」。"""
    result = classify("高血压性肾病有什么症状")

    assert result.subject_name == "高血压性肾病"


# ---------------------------------------------------------------- 同名歧义
DUPLICATED_DICTIONARY = EntityDictionary(
    names_by_object={
        # 图谱里「咳嗽」既是疾病也是症状，这是真实存在的情况
        HealthObject.DISEASE: ("咳嗽", "感冒"),
        HealthObject.SYMPTOM: ("咳嗽",),
    }
)


def _classify_with_duplicates(text: str):
    return QuestionClassifier(FakeDictionaryPort(DUPLICATED_DICTIONARY)).classify(Question(text=text))


def test_ambiguous_name_prefers_symptom_reading():
    """「咳嗽可能是什么病」不能被判成「咳嗽的疾病描述」。"""
    result = _classify_with_duplicates("咳嗽可能是什么疾病")

    assert result.subject_object is HealthObject.SYMPTOM
    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE


def test_ambiguous_name_alone_still_means_symptom():
    result = _classify_with_duplicates("咳嗽")

    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE
    assert result.subject_name == "咳嗽"


def test_disease_still_wins_when_it_is_the_only_match():
    result = _classify_with_duplicates("感冒有什么症状")

    assert result.subject_object is HealthObject.DISEASE
    assert result.qa_type is QaType.DISEASE_SYMPTOM
