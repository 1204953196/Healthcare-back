"""并发去重测试（需求 G-08：避免重复计算）。

要点是两件事必须同时成立：
    同一个问题的并发请求，只真算一次
    但每次提问都要留下自己的记录（审计要追到人）

外加两个边界：不同问题不能互相挡；领跑的请求失败不能连坐。
"""

from __future__ import annotations

import threading
import time

import pytest

from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.application.rag_pipeline import RagPipeline
from app.contexts.consultation.application.single_flight import SingleFlight
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository

# ------------------------------------------------------------------ 假实现
DICTIONARY = EntityDictionary(names_by_object={HealthObject.DISEASE: ("感冒",)})


class FakeDictionaryPort:
    def load(self) -> EntityDictionary:
        return DICTIONARY


class SlowKnowledge:
    """查一次要 0.2 秒，用来制造并发窗口。"""

    name = "慢图谱"

    def __init__(self, delay: float = 0.2, error: Exception | None = None) -> None:
        self._delay = delay
        self._error = error
        self.calls = 0
        self._lock = threading.Lock()

    def check(self) -> DependencyStatus:
        return DependencyStatus(self.name, True)

    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        with self._lock:
            self.calls += 1
        time.sleep(self._delay)
        if self._error:
            raise self._error
        return EvidenceBundle(items=[Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")])


def _use_case(knowledge: SlowKnowledge, **kwargs) -> tuple[AskQuestion, InMemoryAnswerRepository]:
    repository = InMemoryAnswerRepository()
    use_case = AskQuestion(
        pipeline=RagPipeline(
            classifier=QuestionClassifier(FakeDictionaryPort()),
            knowledge=knowledge,
            composer=AnswerComposer(),
        ),
        repository=repository,
        **kwargs,
    )
    return use_case, repository


def _run_concurrently(count: int, target) -> list:
    """让 count 个线程尽可能同时起跑，收集各自结果或异常。"""
    barrier = threading.Barrier(count)
    results: list = [None] * count

    def worker(index: int) -> None:
        barrier.wait()
        try:
            results[index] = target(index)
        except Exception as exc:  # 记录下来，交给断言判断
            results[index] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    return results


# ------------------------------------------------------------------ 单元
def test_same_key_runs_once():
    flight: SingleFlight[str] = SingleFlight()
    calls = 0

    def factory() -> str:
        nonlocal calls
        calls += 1
        time.sleep(0.15)
        return "算好了"

    results = _run_concurrently(5, lambda _: flight.do("同一个问题", factory))

    assert calls == 1
    assert results == ["算好了"] * 5


def test_different_keys_do_not_block_each_other():
    flight: SingleFlight[str] = SingleFlight()
    calls: list[str] = []
    lock = threading.Lock()

    def target(index: int) -> str:
        def factory() -> str:
            with lock:
                calls.append(f"k{index}")
            time.sleep(0.05)
            return f"结果{index}"

        return flight.do(f"k{index}", factory)

    results = _run_concurrently(4, target)

    assert len(calls) == 4  # 四个不同的问题各算一次
    assert results == [f"结果{i}" for i in range(4)]


def test_follower_recomputes_when_leader_fails():
    """领跑者失败不能连坐：跟着的请求自己再算一次。"""
    flight: SingleFlight[str] = SingleFlight()
    attempts = 0
    lock = threading.Lock()

    def factory() -> str:
        nonlocal attempts
        with lock:
            attempts += 1
            first = attempts == 1
        time.sleep(0.15)
        if first:
            raise RuntimeError("第一次故意失败")
        return "第二次成功"

    results = _run_concurrently(3, lambda _: flight.do("易失败的问题", factory))

    failures = [item for item in results if isinstance(item, Exception)]
    successes = [item for item in results if item == "第二次成功"]
    assert len(failures) == 1  # 只有领跑者看到异常
    assert len(successes) == 2  # 其余自己算成功了


def test_waiter_does_not_hang_forever():
    """等太久就自己算，不能让一个慢请求把并发全堵住。"""
    flight: SingleFlight[str] = SingleFlight(wait_seconds=0.05)
    calls = 0
    lock = threading.Lock()

    def factory() -> str:
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.2)
        return "done"

    results = _run_concurrently(3, lambda _: flight.do("慢问题", factory))

    assert all(item == "done" for item in results)
    assert calls > 1  # 超时的等待方各自重算了，没有干等
    assert flight.in_flight == 0  # 全部收尾干净


# ------------------------------------------------------------ 与用例联动
def test_concurrent_questions_compute_once_but_record_each():
    knowledge = SlowKnowledge(delay=0.2)
    use_case, repository = _use_case(knowledge)

    results = _run_concurrently(4, lambda i: use_case.execute("感冒有什么症状", operator=f"咨询员{i}"))

    assert knowledge.calls == 1  # 只查了一次图谱
    assert all(not isinstance(item, Exception) for item in results)

    answer_ids = {item.answer_id for item in results}
    assert len(answer_ids) == 4  # 但四次提问各有各的记录号

    records = repository.list_recent()
    assert len(records) == 4
    assert {record.operator for record in records} == {f"咨询员{i}" for i in range(4)}
    assert {record.content for record in records} == {results[0].content}


def test_concurrent_requests_share_content_not_operator():
    """共享的是回答内容，不能把别人的提问人名字一起共享过来。"""
    use_case, _ = _use_case(SlowKnowledge(delay=0.1))

    results = _run_concurrently(2, lambda i: use_case.execute("感冒有什么症状", operator=f"人{i}"))

    assert results[0].content == results[1].content
    assert {item.operator for item in results} == {"人0", "人1"}
