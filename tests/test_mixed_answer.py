"""复杂问题混合作答测试（FR-022 / FR-024 / FR-025）。

这里要锁住三件事：
    1. 检索是每次提问的必经阶段——图谱命中也不例外（RAG 主链路）
    2. 复杂问题必须两边都查、合并作答，且两块内容在结构上要分开摆
    3. 混合回答的可靠性只能是 partial——文献摘录不是已确认的事实（FR-023）

RAG 改造后多了一条门槛策略：图谱已答全的简单问题，文献只做补充，
门槛更严（mixed_min_score）、条数更少（mixed_limit）；
复杂问题的文献是答案的一部分，用常规门槛。
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.application.rag_pipeline import RagPipeline
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.model.retrieval import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievedChunk,
)
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.domain.service.answer_composer import (
    BOUNDARY_HINT,
    AnswerComposer,
)
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import Complexity, ComplexityJudge
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository

# ------------------------------------------------------------------ 假实现
DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DISEASE: ("感冒", "高血压"),
        HealthObject.SYMPTOM: ("咳嗽",),
    }
)


class FakeDictionaryPort:
    def __init__(self) -> None:
        self._dictionary = DICTIONARY

    def load(self) -> EntityDictionary:
        return self._dictionary


class FakeKnowledge:
    name = "假图谱"

    def __init__(self, items: list[Evidence] | None = None) -> None:
        self._items = items or []
        self.calls = 0

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        self.calls += 1
        return EvidenceBundle(items=list(self._items))


class FakeRetriever:
    name = "假文献库"
    index_version = "test-index-v1"

    def __init__(self, chunks: list[RetrievedChunk] | None = None) -> None:
        self._chunks = chunks if chunks is not None else []
        self.calls = 0
        self.last_min_score: float | None = None

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        self.calls += 1
        self.last_min_score = query.min_score
        return RetrievalResult(
            chunks=tuple(self._chunks),
            trace=RetrievalTrace(
                executed=True,
                candidates=len(self._chunks),
                kept=len(self._chunks),
                top_score=max((c.score for c in self._chunks), default=0.0),
                index_version=self.index_version,
            ),
        )


class FakeGenerator:
    name = "假模型"

    def __init__(self, text: str = "模型综合后的回答。") -> None:
        self._text = text
        self.calls = 0
        self.last_evidences: list[Evidence] = []

    def generate(self, question: Question, evidences: list[Evidence], scene: str) -> str:
        self.calls += 1
        self.last_evidences = list(evidences)
        return self._text


GRAPH_ITEMS = [Evidence(kind=EvidenceKind.GRAPH, title="咳嗽"), Evidence(kind=EvidenceKind.GRAPH, title="鼻塞")]

LITERATURE_ITEMS = [
    Evidence(
        kind=EvidenceKind.LITERATURE,
        title="普通感冒诊治共识",
        summary="普通感冒多为自限性，注意休息、多饮水，一般 5~7 天可缓解。",
        source="普通感冒诊治共识",
    )
]


def _chunks(items: list[Evidence], score: float = 0.9) -> list[RetrievedChunk]:
    """把「期望的文献依据」转成检索器的产出形态。"""
    return [
        RetrievedChunk(
            chunk_id=f"doc{i}:0001",
            doc_id=f"doc{i}",
            doc_title=item.source or item.title,
            page=1,
            text=item.summary or item.title,
            score=score,
            vector_score=score,
        )
        for i, item in enumerate(items, start=1)
    ]


# ------------------------------------------------------------ 复杂度判定
MIXED_MIN_SCORE = 0.6  # 与 configs/base.yaml 的 rag.mixed_min_score 对齐

JUDGE = ComplexityJudge()


def _judge(text: str, qa_type: QaType = QaType.DISEASE_SYMPTOM) -> Complexity:
    interpretation = Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name="感冒",
        qa_type=qa_type,
        confidence=1.0,
    )
    return JUDGE.judge(interpretation, text)


@pytest.mark.parametrize(
    "text",
    [
        "感冒有什么症状",
        "感冒吃什么药",
        "感冒不能吃什么",
        "感冒的病因是什么",
        "感冒有什么并发症",
        "感冒挂什么科",
    ],
)
def test_structured_questions_stay_simple(text):
    """这些都在图谱字段范围内，不该去查文献。"""
    assert _judge(text) is Complexity.SIMPLE


@pytest.mark.parametrize(
    "text",
    [
        "感冒有什么症状，平时要注意什么",
        "吃感冒药有副作用吗",
        "感冒和流感有什么区别",
        "感冒会传染吗",
        "感冒为什么反复发作，机制是什么",
        "感冒严重吗",
    ],
)
def test_questions_beyond_graph_become_complex(text):
    """追问点落在图谱没有的字段上（注意、副作用、区别、传染、机制），只能靠文献补。"""
    assert _judge(text) is Complexity.COMPLEX


def test_unrecognized_question_is_open():
    interpretation = Interpretation.unrecognized()

    assert JUDGE.judge(interpretation, "最近总睡不好，白天该注意什么") is Complexity.OPEN


# ------------------------------------------------------------ 混合作答
def _use_case(
    *,
    knowledge: FakeKnowledge | None = None,
    literature: FakeRetriever | None = None,
    generator: FakeGenerator | None = None,
    mixed_literature_limit: int = 2,
) -> AskQuestion:
    return AskQuestion(
        pipeline=RagPipeline(
            classifier=QuestionClassifier(FakeDictionaryPort()),
            knowledge=knowledge or FakeKnowledge(GRAPH_ITEMS),
            composer=AnswerComposer(),
            retriever=literature,
            generator=generator,
            mixed_literature_limit=mixed_literature_limit,
            mixed_min_score=MIXED_MIN_SCORE,
        ),
        repository=InMemoryAnswerRepository(),
    )


def test_complex_question_combines_both_sources():
    literature = FakeRetriever(_chunks(LITERATURE_ITEMS))
    use_case = _use_case(literature=literature)

    answer = use_case.execute("感冒有什么症状，平时要注意什么")

    assert literature.calls == 1  # 复杂问题同样只检索一次（不做多路重复召回）
    assert answer.status is AnswerStatus.ANSWERED
    assert answer.reliability is Reliability.PARTIAL  # 文献摘录不算已确认事实
    assert "咳嗽" in answer.content  # 结构化事实
    assert "多饮水" in answer.content  # 文献补充
    assert "普通感冒诊治共识" in answer.content  # 出处标出来
    assert "文献" in answer.notice
    kinds = {item.kind for item in answer.evidence.items}
    assert kinds == {EvidenceKind.GRAPH, EvidenceKind.LITERATURE}


def test_simple_question_retrieves_but_template_stays_on_graph():
    """简单问题也检索（RAG 主链路），但图谱已答全时模板不掺文献。"""
    literature = FakeRetriever(_chunks(LITERATURE_ITEMS))
    use_case = _use_case(literature=literature)

    answer = use_case.execute("感冒有什么症状")

    assert literature.calls == 1
    assert answer.reliability is Reliability.SUPPORTED
    # 依据和正文一致：模板没引文献，就不挂文献依据
    kinds = {item.kind for item in answer.evidence.items}
    assert kinds == {EvidenceKind.GRAPH}
    assert answer.rag_trace["kept"] == 1  # 但检索确实跑过、也确实命中了


def test_supplementary_retrieval_uses_stricter_threshold():
    """图谱已答全时，文献只是补充：门槛更严，宁缺勿滥。"""
    literature = FakeRetriever(_chunks(LITERATURE_ITEMS))
    use_case = _use_case(literature=literature)

    use_case.execute("感冒有什么症状")

    assert literature.last_min_score == MIXED_MIN_SCORE


def test_literature_only_question_uses_configured_threshold():
    """图谱没有内容时，文献就是全部答案：用常规门槛，不该被补充门槛挡掉。"""
    literature = FakeRetriever(_chunks(LITERATURE_ITEMS))
    use_case = _use_case(knowledge=FakeKnowledge([]), literature=literature)

    use_case.execute("感冒有什么症状")

    assert literature.last_min_score is None  # None = 用配置里的 min_score


def test_mixed_answer_cites_only_the_agreed_number():
    """正文引了几段、依据里就几条，不能一边说 2 段一边挂 4 条依据。"""
    many = [
        Evidence(
            kind=EvidenceKind.LITERATURE,
            title=f"文献{i}（第 {i} 页）",
            summary=f"第 {i} 段摘录内容。",
            source=f"文献{i}",
        )
        for i in range(1, 5)
    ]
    use_case = _use_case(literature=FakeRetriever(_chunks(many)), mixed_literature_limit=2)

    answer = use_case.execute("感冒有什么症状，要注意什么")

    literature_evidence = [item for item in answer.evidence.items if item.kind is EvidenceKind.LITERATURE]
    assert len(literature_evidence) == 2
    assert "文献1" in answer.content
    assert "文献3" not in answer.content


def test_complex_question_without_literature_still_answers_from_graph():
    """文献查不到，不能连图谱的答案也丢掉。"""
    use_case = _use_case(literature=FakeRetriever([]))

    answer = use_case.execute("感冒有什么症状，吃药有副作用吗")

    assert answer.status is AnswerStatus.ANSWERED
    assert "咳嗽" in answer.content
    assert answer.reliability is Reliability.SUPPORTED


def test_mixed_answer_feeds_both_sources_to_model():
    """FR-025：模型要拿到两边材料才能「综合」，只给图谱它就编不出补充内容。"""
    generator = FakeGenerator()
    use_case = _use_case(literature=FakeRetriever(_chunks(LITERATURE_ITEMS)), generator=generator)

    answer = use_case.execute("感冒有什么症状，要注意什么")

    assert generator.calls == 1
    given = {item.kind for item in generator.last_evidences}
    assert given == {EvidenceKind.GRAPH, EvidenceKind.LITERATURE}
    assert answer.content.startswith("模型综合后的回答。")
    assert "请核对" in answer.notice
    # 有文献内容的回答，边界提示必须带上，不管问的是哪一类
    assert BOUNDARY_HINT in answer.content


# ------------------------------------------------------------ 模板拼装
def _mixed_bundle(structured_names: list[str]) -> tuple[Interpretation, EvidenceBundle, EvidenceBundle]:
    interpretation = Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name="感冒",
        qa_type=QaType.DISEASE_SYMPTOM,
        confidence=1.0,
    )
    structured = EvidenceBundle(
        items=[Evidence(kind=EvidenceKind.GRAPH, title=name) for name in structured_names]
    )
    literature = EvidenceBundle(items=list(LITERATURE_ITEMS))
    return interpretation, structured, literature


def test_mixed_template_keeps_sections_apart():
    """两块内容必须分开摆，揉成一段会让人以为文献摘录也是查证过的。"""
    interpretation, structured, literature = _mixed_bundle(["咳嗽", "鼻塞"])

    composed = AnswerComposer().compose_mixed(interpretation, structured, literature)

    assert composed.content.index("鼻塞") < composed.content.index("补充参考")
    assert "未经人工核验" in composed.content
    assert composed.reliability is Reliability.PARTIAL


def test_mixed_template_adds_boundary_hint_only_once():
    """结构化部分是药品类时模板自带提示，拼接时不能再叠一遍。"""
    interpretation = Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name="感冒",
        qa_type=QaType.DISEASE_DRUG,  # 这类模板内部已经带 BOUNDARY_HINT
        confidence=1.0,
    )
    structured = EvidenceBundle(items=[Evidence(kind=EvidenceKind.GRAPH, title="对乙酰氨基酚")])
    literature = EvidenceBundle(items=list(LITERATURE_ITEMS))

    composed = AnswerComposer().compose_mixed(interpretation, structured, literature)

    assert composed.content.count(BOUNDARY_HINT) == 1
