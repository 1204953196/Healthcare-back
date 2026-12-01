"""问答用例测试：正常作答、空结果、降级、缓存复用。

外部依赖全部换成假实现——用例层的职责就是「编排」，
把这些分支测透，比连真库跑一遍更有价值。
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository


class FakeDictionaryPort:
    def __init__(self) -> None:
        self._dictionary = EntityDictionary(
            names_by_object={
                HealthObject.DISEASE: ("感冒",),
                HealthObject.SYMPTOM: ("咳嗽",),
            }
        )

    def load(self) -> EntityDictionary:
        return self._dictionary


class FakeKnowledge:
    name = "假图谱"

    def __init__(self, items: list[Evidence] | None = None, error: Exception | None = None) -> None:
        self._items = items or []
        self._error = error
        self.calls = 0

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        self.calls += 1
        if self._error:
            raise self._error
        return EvidenceBundle(items=list(self._items))


class FakeCache:
    name = "假缓存"

    def __init__(self) -> None:
        self._store: dict[str, CachedAnswer] = {}

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def get(self, question_text: str) -> CachedAnswer | None:
        return self._store.get(question_text)

    def put(self, question_text: str, answer: CachedAnswer) -> None:
        self._store[question_text] = answer


class FakeLiterature:
    name = "假文献库"

    def __init__(self, items: list[Evidence] | None = None, error: Exception | None = None) -> None:
        self._items = items or []
        self._error = error
        self.calls = 0

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def search(self, question, min_score: float | None = None) -> list[Evidence]:
        self.calls += 1
        if self._error:
            raise self._error
        return self._items


def _literature_evidence() -> list[Evidence]:
    return [
        Evidence(
            kind=EvidenceKind.LITERATURE,
            title="某某高血压研究（第 3 页）",
            summary="限盐有助于降低血压。",
            source="某某高血压研究",
        )
    ]


class FakeGenerator:
    """假的大模型：可以用来验证「改写成功」和「改写失败」两条路。"""

    name = "假模型"

    def __init__(self, text: str = "模型改写后的回答。", error: Exception | None = None) -> None:
        self._text = text
        self._error = error
        self.calls = 0
        self.last_scene = ""

    def generate(self, question, evidences, scene: str) -> str:
        self.calls += 1
        self.last_scene = scene
        if self._error:
            raise self._error
        return self._text


def _use_case(
    knowledge: FakeKnowledge,
    *,
    cache: FakeCache | None = None,
    literature: FakeLiterature | None = None,
    generator: FakeGenerator | None = None,
) -> tuple[AskQuestion, InMemoryAnswerRepository]:
    repository = InMemoryAnswerRepository()
    use_case = AskQuestion(
        classifier=QuestionClassifier(FakeDictionaryPort()),
        knowledge=knowledge,
        composer=AnswerComposer(),
        repository=repository,
        cache=cache,
        literature=literature,
        generator=generator,
    )
    return use_case, repository


def test_answered_with_evidence():
    knowledge = FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽"), Evidence(kind=EvidenceKind.GRAPH, title="发热")])
    use_case, repository = _use_case(knowledge)

    answer = use_case.execute("感冒有什么症状", operator="tester")

    assert answer.status is AnswerStatus.ANSWERED
    assert answer.reliability is Reliability.SUPPORTED
    assert "咳嗽、发热" in answer.content
    assert answer.operator == "tester"
    assert repository.get(answer.answer_id) is not None  # 已落库


def test_empty_result_is_reported_not_invented():
    """ACC-020：查不到就明说，绝不编。"""
    use_case, _ = _use_case(FakeKnowledge([]))

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.INSUFFICIENT
    assert answer.reliability is Reliability.INSUFFICIENT
    assert answer.notice
    assert "知识库" in answer.content


def test_knowledge_failure_degrades_instead_of_raising():
    """ACC-022 / ACC-025：主链路挂了给可读提示，不抛技术错误。"""
    use_case, _ = _use_case(FakeKnowledge(error=RuntimeError("neo4j 掉了")))

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.DEGRADED
    assert "暂时无法访问" in answer.content
    assert "neo4j" not in answer.content  # 技术细节不能出现在回答里


def test_unrecognized_question_gets_guidance():
    use_case, _ = _use_case(FakeKnowledge([]))

    answer = use_case.execute("今天天气怎么样")

    assert answer.status is AnswerStatus.INSUFFICIENT
    assert "高血压有什么症状" in answer.content  # 给了示例问法


def test_cache_reuses_computation_but_records_new_answer():
    knowledge = FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")])
    cache = FakeCache()
    use_case, repository = _use_case(knowledge, cache=cache)

    first = use_case.execute("感冒有什么症状")
    second = use_case.execute("感冒有什么症状")

    assert knowledge.calls == 1  # 第二次没有再查图谱
    assert first.content == second.content
    assert first.answer_id != second.answer_id  # 但两次提问都留了记录
    assert len(repository.list_recent()) == 2


# ------------------------------------------------------------- 文献检索兜底
def test_falls_back_to_literature_when_graph_is_empty():
    use_case, _ = _use_case(FakeKnowledge([]), literature=FakeLiterature(_literature_evidence()))

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.ANSWERED
    assert answer.reliability is Reliability.PARTIAL  # 摘录不等于结论
    assert "限盐有助于降低血压" in answer.content
    assert "某某高血压研究" in answer.content  # 出处要在回答里
    assert answer.notice


def test_open_question_is_answered_by_literature():
    """开放式问题（图谱里根本没有这个实体）走文献。"""
    use_case, _ = _use_case(FakeKnowledge([]), literature=FakeLiterature(_literature_evidence()))

    answer = use_case.execute("最近总是没力气，平时该注意什么")

    assert answer.status is AnswerStatus.ANSWERED
    assert answer.evidence.items[0].kind is EvidenceKind.LITERATURE


def test_graph_hit_skips_literature():
    """FR-024：图谱能答就别多查一次向量库。"""
    literature = FakeLiterature(_literature_evidence())
    use_case, _ = _use_case(
        FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")]),
        literature=literature,
    )

    use_case.execute("感冒有什么症状")

    assert literature.calls == 0


def test_literature_failure_does_not_break_question():
    use_case, _ = _use_case(FakeKnowledge([]), literature=FakeLiterature(error=RuntimeError("向量库挂了")))

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.INSUFFICIENT
    assert "向量库" not in answer.content  # 技术细节不外露


def test_both_sources_empty_reports_insufficient():
    use_case, _ = _use_case(FakeKnowledge([]), literature=FakeLiterature([]))

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.INSUFFICIENT
    assert answer.reliability is Reliability.INSUFFICIENT


# --------------------------------------------------------------- 模型生成
def test_model_rewrites_answer_and_adds_notice():
    generator = FakeGenerator("「感冒」常见症状是咳嗽、鼻塞，建议多休息。")
    use_case, _ = _use_case(
        FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")]),
        generator=generator,
    )

    answer = use_case.execute("感冒有什么症状")

    assert generator.calls == 1
    assert answer.content == "「感冒」常见症状是咳嗽、鼻塞，建议多休息。"
    assert "请核对" in answer.notice


def test_model_answer_for_drug_question_keeps_boundary_hint():
    """换生成方式不能丢掉合规提示（业务规则 10.4）。"""
    use_case, _ = _use_case(
        FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="对乙酰氨基酚")]),
        generator=FakeGenerator("可以使用对乙酰氨基酚。"),
    )

    answer = use_case.execute("感冒吃什么药")

    assert "不构成诊断或用药建议" in answer.content


def test_generation_failure_falls_back_to_template():
    """ACC-025：模型挂了也必须给出能用的回答。"""
    use_case, _ = _use_case(
        FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")]),
        generator=FakeGenerator(error=TimeoutError("模型超时")),
    )

    answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.ANSWERED
    assert "咳嗽" in answer.content  # 模板回答仍在
    assert "模型" not in answer.notice  # 没有用模型，就不该提示「已由模型组织」


def test_empty_model_output_falls_back_to_template():
    use_case, _ = _use_case(
        FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")]),
        generator=FakeGenerator(text="   "),
    )

    answer = use_case.execute("感冒有什么症状")

    assert "咳嗽" in answer.content


# ------------------------------------------------------ 落库失败不应影响回答
class _BrokenRepository(InMemoryAnswerRepository):
    """模拟写库时抛出的异常，用来确认问答本身不会被拖垮。"""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def save(self, answer) -> None:
        raise self._error


def _use_case_with_repository(repository) -> AskQuestion:
    return AskQuestion(
        classifier=QuestionClassifier(FakeDictionaryPort()),
        knowledge=FakeKnowledge([Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")]),
        composer=AnswerComposer(),
        repository=repository,
    )


def test_missing_table_does_not_break_answering(caplog):
    """表没建也要能答——记录可以补，回答已经生成了。"""
    import logging

    from app.contexts.consultation.application import ask_question as module

    module._missing_table_warned = False
    repository = _BrokenRepository(Exception(1146, "Table 'healthcare.qa_answer_records' doesn't exist"))
    use_case = _use_case_with_repository(repository)

    with caplog.at_level(logging.ERROR):
        answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.ANSWERED
    assert "咳嗽" in answer.content
    # 提示必须给出可执行的下一步，而不是只说「写失败」
    assert "app.initdb" in caplog.text


def test_missing_table_warning_is_logged_only_once(caplog):
    """每个请求打一遍会把日志淹没，这类环境问题只提示一次就够。"""
    import logging

    from app.contexts.consultation.application import ask_question as module

    module._missing_table_warned = False
    repository = _BrokenRepository(Exception(1146, "Table 'x' doesn't exist"))
    use_case = _use_case_with_repository(repository)

    with caplog.at_level(logging.ERROR):
        use_case.execute("感冒有什么症状")
        use_case.execute("感冒有什么症状")

    assert caplog.text.count("app.initdb") == 1


def test_other_write_failures_are_logged_with_traceback(caplog):
    """普通写库故障仍然要留完整堆栈，别被「表不存在」的文案盖掉。"""
    import logging

    from app.contexts.consultation.application import ask_question as module

    module._missing_table_warned = False
    repository = _BrokenRepository(ConnectionError("数据库掉线"))
    use_case = _use_case_with_repository(repository)

    with caplog.at_level(logging.ERROR):
        answer = use_case.execute("感冒有什么症状")

    assert answer.status is AnswerStatus.ANSWERED
    assert "问答记录写入失败" in caplog.text
    assert "app.initdb" not in caplog.text
