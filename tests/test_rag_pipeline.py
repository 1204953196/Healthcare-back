"""RAG 管道测试：五个阶段的衔接口。

单测各阶段还不够——RAG 出问题多半出在「阶段之间」：
检索结果没进上下文、上下文编号和引用清单错位、模型输出没人校验。
这里用假实现把整条链路跑通，钉住这些衔接点。
"""

from __future__ import annotations

from app.contexts.consultation.application.rag_pipeline import RagPipeline
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.model.retrieval import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievedChunk,
)
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier


class FakeDictionaryPort:
    def load(self) -> EntityDictionary:
        return EntityDictionary(
            names_by_object={HealthObject.DISEASE: ("感冒",), HealthObject.SYMPTOM: ("咳嗽",)}
        )


class FakeKnowledge:
    name = "假图谱"

    def __init__(self, items: list[Evidence] | None = None, error: Exception | None = None) -> None:
        self._items = items or []
        self._error = error

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        if self._error:
            raise self._error
        return EvidenceBundle(items=list(self._items))


class FakeRetriever:
    name = "假检索"
    index_version = "idx-2026-12-01"

    def __init__(self, chunks: list[RetrievedChunk] | None = None) -> None:
        self._chunks = chunks or []
        self.calls = 0

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        self.calls += 1
        return RetrievalResult(
            chunks=tuple(self._chunks),
            trace=RetrievalTrace(
                executed=True,
                candidates=len(self._chunks),
                kept=len(self._chunks),
                top_score=max((c.score for c in self._chunks), default=0.0),
                index_version=self.index_version,
                elapsed_ms=7,
            ),
        )


class FakeGenerator:
    name = "假模型"

    def __init__(self, text: str) -> None:
        self._text = text
        self.last_evidences: list[Evidence] = []

    def generate(self, question, evidences, scene: str) -> str:
        self.last_evidences = list(evidences)
        return self._text


CHUNKS = [
    RetrievedChunk(
        chunk_id="cold:0002",
        doc_id="cold",
        doc_title="普通感冒诊治共识",
        page=3,
        text="普通感冒多为自限性，注意休息、多饮水，一般五到七天可缓解。",
        score=0.86,
        vector_score=0.86,
    )
]

GRAPH = [Evidence(kind=EvidenceKind.GRAPH, title="咳嗽"), Evidence(kind=EvidenceKind.GRAPH, title="鼻塞")]


def _pipeline(
    *,
    knowledge: FakeKnowledge | None = None,
    retriever: FakeRetriever | None = None,
    generator: FakeGenerator | None = None,
    always_retrieve: bool = True,
) -> RagPipeline:
    return RagPipeline(
        classifier=QuestionClassifier(FakeDictionaryPort()),
        knowledge=knowledge or FakeKnowledge(GRAPH),
        composer=AnswerComposer(),
        retriever=retriever,
        generator=generator,
        always_retrieve=always_retrieve,
    )


# ------------------------------------------------------------------ 链路衔接
def test_context_and_citations_are_consistent():
    """编号清单必须和依据一一对应，前端才能把 [2] 指到第二条依据。"""
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS)).run(
        Question("感冒有什么症状，平时要注意什么")
    )

    assert len(outcome.context.citations) == len(outcome.evidence.items)
    assert [c.index for c in outcome.context.citations] == list(
        range(1, len(outcome.evidence.items) + 1)
    )
    assert outcome.context.citations[0].verified is True  # 图谱在前
    assert outcome.context.citations[-1].verified is False  # 文献在后


def test_trace_records_index_version_and_counts():
    """trace 要能回答「这次检索命中了什么、用的哪版索引」。"""
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS)).run(Question("感冒有什么症状"))

    assert outcome.trace.executed is True
    assert outcome.trace.index_version == "idx-2026-12-01"
    assert outcome.trace.kept == 1
    assert outcome.trace.top_score > 0


def test_retrieval_is_skipped_only_when_switched_off():
    """过渡开关：关掉之后图谱命中就不检索，但 trace 必须说明原因。"""
    retriever = FakeRetriever(CHUNKS)
    outcome = _pipeline(retriever=retriever, always_retrieve=False).run(Question("感冒有什么症状"))

    assert retriever.calls == 0
    assert outcome.trace.executed is False
    assert "跳过" in outcome.trace.reason


def test_model_receives_full_context_including_literature():
    """模型拿到的必须是「图谱 + 文献」的完整上下文，否则综合不出补充内容。"""
    generator = FakeGenerator("普通感冒多为自限性，注意休息、多饮水[3]。")
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS), generator=generator).run(
        Question("感冒有什么症状，要注意什么")
    )

    kinds = {item.kind for item in generator.last_evidences}
    assert kinds == {EvidenceKind.GRAPH, EvidenceKind.LITERATURE}
    assert outcome.used_model is True


# ------------------------------------------------------------------ 校验关卡
def test_invented_citation_downgrades_reliability():
    """模型编了个不存在的编号，可靠性必须降级并提示核对。"""
    generator = FakeGenerator("感冒常见症状是咳嗽、鼻塞[9]。")
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS), generator=generator).run(
        Question("感冒有什么症状，要注意什么")
    )

    assert outcome.grounding is not None
    assert outcome.grounding.invalid == (9,)
    assert outcome.reliability is Reliability.PARTIAL
    assert "不存在的资料编号" in outcome.notice


def test_grounded_model_answer_still_not_supported_with_literature():
    """含未核验文献时，模型回答最高只能 partial——不给虚假的确定感。"""
    generator = FakeGenerator("普通感冒多为自限性，注意休息、多饮水[3]。")
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS), generator=generator).run(
        Question("感冒有什么症状，要注意什么")
    )

    assert outcome.reliability is Reliability.PARTIAL


def test_template_answer_keeps_supported_when_graph_answers():
    """模板只陈述图谱事实时，可靠性不该被检索进来的文献连带拉低。"""
    outcome = _pipeline(retriever=FakeRetriever(CHUNKS)).run(Question("感冒有什么症状"))

    assert outcome.reliability is Reliability.SUPPORTED
    assert outcome.used_model is False
    assert "多饮水" not in outcome.content  # 模板保守：不掺未核验内容


# ------------------------------------------------------------------ 降级
def test_graph_failure_falls_back_to_literature():
    """图谱挂了但检索正常：照样能答，这正是 RAG 的容错价值。"""
    outcome = _pipeline(
        knowledge=FakeKnowledge(error=RuntimeError("neo4j 掉了")),
        retriever=FakeRetriever(CHUNKS),
    ).run(Question("感冒有什么症状"))

    assert outcome.status is AnswerStatus.ANSWERED
    assert "多饮水" in outcome.content
    assert outcome.reliability is Reliability.PARTIAL


def test_both_down_is_degraded_not_error():
    outcome = _pipeline(
        knowledge=FakeKnowledge(error=RuntimeError("neo4j 掉了")),
    ).run(Question("感冒有什么症状"))

    assert outcome.status is AnswerStatus.DEGRADED
    assert outcome.stage == "degraded"


def test_no_evidence_is_insufficient_with_reason():
    outcome = _pipeline(knowledge=FakeKnowledge([]), retriever=FakeRetriever([])).run(
        Question("感冒有什么症状")
    )

    assert outcome.status is AnswerStatus.INSUFFICIENT
    assert "知识库" in outcome.content
