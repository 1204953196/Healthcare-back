"""用例：咨询人员提一个问题，拿到一条带依据的回答。

这个类现在只负责「一次提问的外围工作」，真正的问答在 RagPipeline 里：

    校验问题 → 查缓存 →〔并发去重〕→ 跑 RAG 管道 → 落库 → 回填缓存

为什么把主流程挪走？因为它已经长到不属于「应用编排」的范畴了：
检索、上下文组装、生成、接地校验各自有独立的取舍和测试点，
混在一个类里既看不清阶段边界，也没法单独回归。现在这里只看得到副作用
（缓存、并发、落库），阶段逻辑全部下沉到管道。

几个降级点，全都不让用户看到技术错误：
    缓存故障    → 跳过缓存，正常问答
    图谱故障    → 只要检索还有结果就照常作答（RAG 的价值就在这里）
    检索故障    → 忽略，用图谱事实作答；两者都挂才说「暂时不可用」
    查不到数据  → 明确说「没找到」，绝不编造（ACC-020）
    生成故障    → 退回模板回答

缓存键为什么带命名空间？RAG 的答案是「这份索引 + 这个提示词 + 这个模型」
共同产出的。换索引、改提示词之后如果还用老键，用户会拿到上一版知识的答案，
而且看不出是缓存——这类问题排查起来极贵，所以宁可让缓存整体失效一次。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from app.contexts.consultation.application.rag_pipeline import RagOutcome, RagPipeline
from app.contexts.consultation.application.single_flight import SingleFlight
from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.cache import AnswerCache

logger = logging.getLogger(__name__)

# 「表不存在」的提示只打一次：每个请求都打一遍会把日志淹没，
# 但这类问题又不能悄悄略过，所以用 error 级并直接给出该执行的命令
_missing_table_warned = False


def _is_missing_table(exc: Exception) -> bool:
    """MySQL 错误码 1146 = 表不存在。

    这类失败和「数据库连不上」不是一回事：连得上、库也在，只是没建表，
    照着重试一百次也不会好，得去初始化。
    """
    args = getattr(exc, "args", ())
    return bool(args) and args[0] == 1146


def _warn_missing_table_once(exc: Exception) -> None:
    global _missing_table_warned
    if _missing_table_warned:
        return
    logger.error(
        "问答记录表不存在，本次及后续落库都会被跳过。先执行 `python -m app.initdb` 建表。（%s）",
        exc,
    )
    _missing_table_warned = True


class AskQuestion:
    def __init__(
        self,
        pipeline: RagPipeline,
        repository: AnswerRepository,
        cache: AnswerCache | None = None,
        single_flight: SingleFlight[CachedAnswer] | None = None,
        cache_namespace: str = "",
    ) -> None:
        self._pipeline = pipeline
        self._repository = repository
        self._cache = cache
        # 进程内并发去重，详见 single_flight.py 里的取舍说明
        self._single_flight = single_flight or SingleFlight[CachedAnswer]()
        # 索引版本 + 提示词版本 + 模型名。空串表示不隔离（仅测试用）
        self._cache_namespace = cache_namespace

    def execute(self, text: str, operator: str = "") -> Answer:
        question = Question(text=text, operator=operator or None)
        key = self._key(question)

        cached = self._read_cache(key)
        if cached is not None:
            logger.info("命中缓存：%s", key)
            return self._persist(question, self._restore(question, cached, hit=True))

        # 缓存挡得住「先后重复」，挡不住「同时重复」——
        # 这里让同问题的并发请求只算一次，结果大家共用
        computed = self._single_flight.do(key, lambda: self._compute(question, key))

        # 但每次提问都要各留一条记录（审计要追到人），所以 Answer 在这里才新建
        return self._persist(question, self._restore(question, computed, hit=False))

    # ---------------------------------------------------------------- 主流程
    def _compute(self, question: Question, key: str) -> CachedAnswer:
        """跑一次 RAG 管道。返回 CachedAnswer 供并发请求共用。"""
        outcome = self._pipeline.run(question)
        answer = self._build(question, outcome)
        self._write_cache(key, answer)
        return CachedAnswer.from_answer(answer)

    def _key(self, question: Question) -> str:
        if not self._cache_namespace:
            return question.cache_key
        return f"{self._cache_namespace}|{question.cache_key}"

    def refresh_cache_namespace(self, namespace: str) -> None:
        """管理端重建索引后刷新命名空间。

        老键即使还在缓存里也不会再被命中；配合 cache.clear() 一起用，
        保证「换了知识库还拿旧答案」不会发生。
        """
        if namespace and namespace != self._cache_namespace:
            logger.info("缓存命名空间已更新：%s → %s", self._cache_namespace, namespace)
            self._cache_namespace = namespace

    # ------------------------------------------------------------------ 构造
    def _build(self, question: Question, outcome: RagOutcome) -> Answer:
        return Answer(
            answer_id=uuid.uuid4().hex,
            question=question.text,
            content=outcome.content,
            status=outcome.status,
            reliability=outcome.reliability,
            notice=outcome.notice,
            evidence=outcome.evidence,
            operator=question.operator or "",
            created_at=datetime.now(),
            rag_trace=outcome.trace.as_dict(),
            grounding=outcome.grounding.as_dict() if outcome.grounding else {},
            used_model=outcome.used_model,
        )

    def _restore(self, question: Question, cached: CachedAnswer, *, hit: bool) -> Answer:
        """把算好的结果还原成一次「本次提问」的记录。

        不管这份结果来自进程内缓存还是刚才的并发合并，都要重新生成
        answer_id 和时间，否则同一条记录会被写两次、历史里也分不清是谁问的。

        hit 区分「真的命中缓存」和「刚算完复用给并发请求」——
        两者都走这条路径，但只有前者该在 trace 里标 cached。
        """
        trace = dict(cached.trace)
        if trace and hit:
            trace["cached"] = True
        return Answer(
            answer_id=uuid.uuid4().hex,
            question=question.text,
            content=cached.content,
            status=cached.status,
            reliability=cached.reliability,
            notice=cached.notice,
            evidence=EvidenceBundle(items=list(cached.evidence), total=cached.evidence_total),
            operator=question.operator or "",
            created_at=datetime.now(),
            rag_trace=trace,
            grounding=dict(cached.grounding),
            used_model=cached.used_model,
        )

    # ------------------------------------------------------------------ 副作用
    def _persist(self, question: Question, answer: Answer) -> Answer:
        """落库失败不能让整个问答失败——记录可以补，回答已经生成了。

        但「表根本不存在」这类问题必须显眼：它不是偶发故障，而是环境没准备好，
        而且接口照样返回 200，不主动提示就会一直以为记录写进去了。
        """
        try:
            self._repository.save(answer)
        except Exception as exc:
            if _is_missing_table(exc):
                _warn_missing_table_once(exc)
            else:
                logger.exception("问答记录写入失败：%s", answer.answer_id)
        return answer

    def _read_cache(self, key: str) -> CachedAnswer | None:
        if self._cache is None:
            return None
        return self._cache.get(key)

    def _write_cache(self, key: str, answer: Answer) -> None:
        # 只有正常作答才值得缓存；降级和依据不足的回答很快会变化
        if self._cache is None or answer.status is not AnswerStatus.ANSWERED:
            return
        self._cache.put(key, CachedAnswer.from_answer(answer))
