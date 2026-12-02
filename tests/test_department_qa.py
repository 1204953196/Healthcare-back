"""科室问答测试。

科室维度有两个容易出错的地方，这里各锁一遍：
    1. 「挂什么科」和「做什么检查」长得像，判定顺序错了就答非所问
    2. 科室标签里混了「肝病」「内科」这类不能作主语的名字，加载时就得挡掉
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.infrastructure.neo4j_dictionary import (
    EXCLUDED_DEPARTMENTS,
    Neo4jEntityDictionary,
)


class FakeDictionaryPort:
    def __init__(self, dictionary: EntityDictionary) -> None:
        self._dictionary = dictionary

    def load(self) -> EntityDictionary:
        return self._dictionary


DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DISEASE: ("感冒", "高血压"),
        HealthObject.DEPARTMENT: ("呼吸内科", "心内科"),
    }
)


def _classify(text: str):
    classifier = QuestionClassifier(FakeDictionaryPort(DICTIONARY))
    return classifier.classify(Question(text=text))


# ---------------------------------------------------------------- 问题理解
@pytest.mark.parametrize(
    "text",
    [
        "感冒挂什么科",
        "感冒应该挂哪个科",
        "感冒看什么科",
        "感冒去什么科室",
        "高血压的就诊科室",
    ],
)
def test_disease_asks_for_department(text):
    result = _classify(text)

    assert result.qa_type is QaType.DISEASE_DEPARTMENT
    assert result.subject_object is HealthObject.DISEASE
    assert result.subject_name in {"感冒", "高血压"}
    assert result.confidence == pytest.approx(1.0)


def test_check_question_is_not_taken_as_department():
    """「做什么检查」里没有「科」，不能被科室规则抢走。"""
    result = _classify("感冒需要做什么检查")

    assert result.qa_type is QaType.DISEASE_CHECK


def test_department_only_defaults_to_reverse_lookup():
    """只给科室名时，按默认问法理解成「这个科看什么病」。"""
    result = _classify("心内科")

    assert result.qa_type is QaType.DEPARTMENT_TO_DISEASE
    assert result.subject_object is HealthObject.DEPARTMENT
    assert result.subject_name == "心内科"
    assert result.confidence == pytest.approx(0.8)


def test_department_subject_is_no_longer_ignored():
    """回归测试：科室曾经被排除在主语之外，那次是功能缺口。"""
    result = _classify("呼吸内科看什么病")

    assert result.is_actionable
    assert result.subject_object is HealthObject.DEPARTMENT


# ---------------------------------------------------------------- 回答组织
def _bundle(*names: str) -> EvidenceBundle:
    bundle = EvidenceBundle()
    for name in names:
        bundle = bundle.add(
            Evidence(kind=EvidenceKind.GRAPH, title=name, summary="belongs_to", source="知识图谱/health")
        )
    return bundle


def test_compose_disease_to_department():
    interpretation = Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name="感冒",
        qa_type=QaType.DISEASE_DEPARTMENT,
        confidence=1.0,
    )

    answer = AnswerComposer().compose(interpretation, _bundle("呼吸内科"))

    assert "感冒" in answer.content
    assert "呼吸内科" in answer.content
    assert "遵医嘱" not in answer.content  # 科室不涉及用药，不需要边界提示


def test_compose_department_to_disease_truncates_long_list():
    """皮肤科挂着六百多个疾病，不能一次全倒出来。"""
    interpretation = Interpretation(
        subject_object=HealthObject.DEPARTMENT,
        subject_name="皮肤科",
        qa_type=QaType.DEPARTMENT_TO_DISEASE,
        confidence=0.8,
    )
    bundle = _bundle(*[f"皮肤病{i}" for i in range(30)])

    answer = AnswerComposer().compose(interpretation, bundle)

    assert "皮肤科" in answer.content
    assert "另有 10 项未列出" in answer.content


# ---------------------------------------------------------------- 词典加载
class FakeNeo4jClient:
    """只回一个科室列表，用来验证加载过滤。"""

    def __init__(self, names: list[str]) -> None:
        self._names = names

    def run(self, query, parameters=None):
        return [{"name": name} for name in self._names]


def test_dictionary_skips_unusable_departments():
    names = ["呼吸内科", "心内科", "皮肤科", "内科", "外科", "儿科", "肝病", "减肥", "其他科室"]
    dictionary = Neo4jEntityDictionary(FakeNeo4jClient(names)).load()

    loaded = dictionary.names_by_object[HealthObject.DEPARTMENT]

    assert set(loaded) == {"呼吸内科", "心内科", "皮肤科"}
    # 被挡掉的名字不该再作为主语出现
    assert "肝病" not in loaded
    assert EXCLUDED_DEPARTMENTS.issuperset({"内科", "外科", "儿科", "肝病", "减肥"})
