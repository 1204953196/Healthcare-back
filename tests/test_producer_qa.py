"""药品→厂商问答测试。

「阿苯达唑胶囊有哪些牌子」这类问题，主语是药品、答案是厂商。三个易错点各锁一遍：
    1. 厂商侧关键词（牌子 / 厂家 / 厂商）要能把药品从默认的「反查疾病」改判成「查厂商」；
    2. 没有厂商词时不能被劫持——「治什么病」仍走 DRUG_TO_DISEASE；
    3. 图谱查询以 Drug 为起点沿 produced_by 取 Producer 名，变量名不能引用错。
"""

from __future__ import annotations

import pytest

from app.config import Neo4jConfig
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.intent_rules import asks_for_producer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.infrastructure.neo4j_knowledge import Neo4jKnowledge


class FakeDictionaryPort:
    def __init__(self, dictionary: EntityDictionary) -> None:
        self._dictionary = dictionary

    def load(self) -> EntityDictionary:
        return self._dictionary


DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DRUG: ("阿苯达唑胶囊", "阿莫西林"),
        HealthObject.DISEASE: ("蛔虫病",),
    }
)


def _classify(text: str):
    return QuestionClassifier(FakeDictionaryPort(DICTIONARY)).classify(Question(text=text))


# ---------------------------------------------------------------- 问题理解
@pytest.mark.parametrize(
    "text",
    [
        "阿苯达唑胶囊有哪些牌子",
        "阿苯达唑胶囊有什么厂家",
        "阿苯达唑胶囊的生产厂商",
        "阿苯达唑胶囊是哪个厂家生产的",
    ],
)
def test_drug_asks_for_producer(text):
    result = _classify(text)

    assert result.qa_type is QaType.DRUG_TO_PRODUCER
    assert result.subject_object is HealthObject.DRUG
    assert result.subject_name == "阿苯达唑胶囊"
    assert result.confidence == pytest.approx(1.0)
    assert result.is_actionable


def test_drug_without_producer_keyword_still_defaults_to_disease():
    """没有厂商词时不能被劫持：「治什么病」仍是药品反查疾病。"""
    result = _classify("阿苯达唑胶囊治什么病")

    assert result.qa_type is QaType.DRUG_TO_DISEASE


def test_producer_keyword_helper():
    assert asks_for_producer("有哪些牌子")
    assert asks_for_producer("什么厂家")
    assert not asks_for_producer("治什么病")


# ---------------------------------------------------------------- 图谱查询
class FakeNeo4jClient:
    """只回厂商名单，并记下收到的查询，用来核对起点变量与关系名。"""

    def __init__(self, names: list[str]) -> None:
        self._names = names
        self.last_query: str | None = None
        self.last_params: dict | None = None

    def single(self, query, parameters=None):
        self.last_query = query
        self.last_params = parameters
        return {"names": self._names, "total": len(self._names)}


def _config() -> Neo4jConfig:
    return Neo4jConfig(uri="bolt://x", user="neo4j", password="p", database="health")


def test_query_drug_producer_shape_and_names():
    client = FakeNeo4jClient(["华北制药", "石药集团"])
    knowledge = Neo4jKnowledge(client, _config())

    interpretation = Interpretation(
        subject_object=HealthObject.DRUG,
        subject_name="阿苯达唑胶囊",
        qa_type=QaType.DRUG_TO_PRODUCER,
        confidence=1.0,
    )
    bundle = knowledge.query(interpretation)

    # 起点是 Drug、沿 produced_by 指向 Producer，且 WHERE 校验用 g 而不是 d
    assert "(g:Drug {name: $name})" in client.last_query
    assert "[:produced_by]->(t:Producer)" in client.last_query
    assert "WHERE g.name IS NOT NULL" in client.last_query
    assert client.last_params == {"name": "阿苯达唑胶囊"}

    assert [item.title for item in bundle.items] == ["华北制药", "石药集团"]
    assert bundle.known_total == 2


def test_query_drug_producer_empty_returns_no_evidence():
    """图谱没有可用厂商边时，返回空依据，由上层如实回退到「依据不足」。"""
    knowledge = Neo4jKnowledge(FakeNeo4jClient([]), _config())

    interpretation = Interpretation(
        subject_object=HealthObject.DRUG,
        subject_name="阿苯达唑胶囊",
        qa_type=QaType.DRUG_TO_PRODUCER,
        confidence=1.0,
    )

    assert not knowledge.query(interpretation)


# ---------------------------------------------------------------- 回答组织
def test_compose_drug_producer_list():
    interpretation = Interpretation(
        subject_object=HealthObject.DRUG,
        subject_name="阿苯达唑胶囊",
        qa_type=QaType.DRUG_TO_PRODUCER,
        confidence=1.0,
    )
    knowledge = Neo4jKnowledge(FakeNeo4jClient(["华北制药", "石药集团"]), _config())
    bundle = knowledge.query(interpretation)

    answer = AnswerComposer().compose(interpretation, bundle)

    assert "阿苯达唑胶囊" in answer.content
    assert "华北制药" in answer.content
    assert "石药集团" in answer.content
    # 厂商清单不涉及用药剂量/疗效，不需要健康边界提示
    assert "遵医嘱" not in answer.content
