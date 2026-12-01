"""用例：咨询人员提一个问题，拿到一条带依据的回答。

编排顺序（对应需求第 11 章的问答流程）：

    校验问题 → 查缓存 → 理解问题 → 判断要查什么资料 → 查知识图谱
             →〔复杂问题〕再查文献 → 组织回答 → 判定可靠性 → 落库 → 回填缓存

几个降级点，全都不让用户看到技术错误：
    缓存故障    → 跳过缓存，正常问答
    图谱故障    → 先试文献；文献也没有才返回「暂时不可用」
    文献故障    → 忽略，不影响图谱给出的答案
    查不到数据  → 明确说「没找到」，绝不编造（ACC-020）
    生成故障    → 退回模板回答

什么时候同时查图谱和文献？只有复杂度判定为「复杂」时（FR-024）：
前半句图谱能答、后半句（副作用、注意事项、区别…）图谱没有对应字段，
这时才两边都查再合并（FR-022）。简单问题多查一次向量库纯属浪费。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from app.contexts.consultation.application.single_flight import SingleFlight
from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus, Reliability
from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.cache import AnswerCache
from app.contexts.consultation.domain.port.generator import AnswerGeneratorPort
from app.contexts.consultation.domain.port.knowledge import KnowledgeGraphPort
from app.contexts.consultation.domain.port.literature import LiteraturePort
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import Complexity, ComplexityJudge
from app.contexts.consultation.fallback import messages

logger = logging.getLogger(__name__)

# 模型改写后要提醒咨询人员核对——它组织的是语言，不是事实
MODEL_NOTICE = "本条回答由模型依据所列依据组织，请核对后再对外使用。"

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
        classifier: QuestionClassifier,
        knowledge: KnowledgeGraphPort,
        composer: AnswerComposer,
        repository: AnswerRepository,
        cache: AnswerCache | None = None,
        literature: LiteraturePort | None = None,
        generator: AnswerGeneratorPort | None = None,
        complexity: ComplexityJudge | None = None,
        mixed_literature_limit: int = 2,
        mixed_min_score: float | None = None,
        single_flight: SingleFlight | None = None,
    ) -> None:
        self._classifier = classifier
        self._knowledge = knowledge
        self._composer = composer
        self._repository = repository
        self._cache = cache
        self._literature = literature
        self._generator = generator
        self._complexity = complexity or ComplexityJudge()
        # 混合作答时文献只是补充，占太多篇幅会盖过图谱给的主体内容
        self._mixed_literature_limit = mixed_literature_limit
        # 混合作答对文献的相关性要求比「只能靠文献」时更严
        self._mixed_min_score = mixed_min_score
        # 进程内并发去重，详见 single_flight.py 里的取舍说明
        self._single_flight = single_flight or SingleFlight[CachedAnswer]()

    def execute(self, text: str, operator: str = "") -> Answer:
        question = Question(text=text, operator=operator or None)

        cached = self._read_cache(question)
        if cached is not None:
            logger.info("命中缓存：%s", question.cache_key)
            return self._persist(question, self._replay(question, cached))

        # 缓存挡得住「先后重复」，挡不住「同时重复」——
        # 这里让同问题的并发请求只算一次，结果大家共用
        computed = self._single_flight.do(question.cache_key, lambda: self._compute(question))

        # 但每次提问都要各留一条记录（审计要追到人），所以 Answer 在这里才新建
        return self._persist(question, self._replay(question, computed))

    def _compute(self, question: Question) -> CachedAnswer:
        """真正干活的那一段：理解 → 查图谱 →〔必要时〕查文献 → 组织回答。

        返回 CachedAnswer 而不是 Answer，是因为要被并发请求共用：
        回答内容可以共享，answer_id、提问人、时间这些必须各算各的。
        """
        interpretation = self._interpret(question)
        answer = self._build_answer(question, interpretation)
        self._write_cache(question, answer)
        return CachedAnswer.from_answer(answer)

    # ---------------------------------------------------------------- 主流程
    def _build_answer(self, question: Question, interpretation: Interpretation | None) -> Answer:
        if interpretation is None:
            # 实体词典都取不到，说明图谱整体不可用
            return self._degraded(question)

        complexity = self._complexity.judge(interpretation, question.text)

        graph_evidence = (
            self._query_knowledge(interpretation) if interpretation.is_actionable else EvidenceBundle()
        )

        if graph_evidence:
            if complexity is Complexity.COMPLEX:
                literature = self._search_literature(question, min_score=self._mixed_min_score)
                if literature:
                    logger.info("复杂问题，图谱 + 文献合并作答：%s", question.text)
                    return self._from_mixed(question, interpretation, graph_evidence, literature)
            return self._from_graph(question, interpretation, graph_evidence)

        # 图谱没答上来：可能没问清、可能查不到、也可能图谱挂了 —— 都先试试文献
        literature = self._search_literature(question)
        if literature:
            return self._from_literature(question, literature)

        if graph_evidence is None:
            return self._degraded(question)

        return self._empty_result(question, interpretation)

    # ---------------------------------------------------------------- 分支结果
    def _from_graph(
        self, question: Question, interpretation: Interpretation, evidence: EvidenceBundle
    ) -> Answer:
        composed = self._composer.compose(interpretation, evidence)
        content, used_model = self._polish(
            question, evidence, composed.content, interpretation.qa_type.value
        )
        if used_model:
            content = self._composer.with_boundary(content, interpretation.qa_type)

        status = (
            AnswerStatus.ANSWERED
            if composed.reliability is not Reliability.INSUFFICIENT
            else AnswerStatus.INSUFFICIENT
        )
        return self._answer(
            question,
            content=content,
            status=status,
            reliability=composed.reliability,
            notice=self._merge_notice(composed.notice, used_model),
            evidence=evidence,
        )

    def _from_literature(self, question: Question, evidence: EvidenceBundle) -> Answer:
        composed = self._composer.compose_from_literature(question.text, evidence)
        content, used_model = self._polish(
            question, evidence, composed.content, "开放式咨询（依据为文献摘录）"
        )
        return self._answer(
            question,
            content=content,
            status=AnswerStatus.ANSWERED,
            reliability=composed.reliability,
            notice=self._merge_notice(composed.notice, used_model),
            evidence=evidence,
        )

    def _from_mixed(
        self,
        question: Question,
        interpretation: Interpretation,
        structured: EvidenceBundle,
        literature: EvidenceBundle,
    ) -> Answer:
        """图谱 + 文献合并作答（FR-022）。

        两块依据都交给模型，它才有完整材料可以「综合」——这正是 FR-025 说的
        「先确定疾病、再查医学资料、最后综合」。模型不可用时退回模板拼接。
        """
        # 先截到限定条数再组织回答，保证「正文里引了几段」和「依据里有几条」一致
        cited = EvidenceBundle(items=literature.items[: self._mixed_literature_limit])
        composed = self._composer.compose_mixed(interpretation, structured, cited)
        combined = structured.extend(cited.items)
        content, used_model = self._polish(
            question, combined, composed.content, f"{interpretation.qa_type.value}（图谱 + 文献）"
        )
        if used_model:
            # 混合作答里始终有文献摘录，不管问的是哪一类，边界提示都得带上
            content = self._composer.ensure_boundary(content)

        return self._answer(
            question,
            content=content,
            status=AnswerStatus.ANSWERED,
            reliability=composed.reliability,
            notice=self._merge_notice(composed.notice, used_model),
            evidence=combined,
        )

    def _degraded(self, question: Question) -> Answer:
        return self._answer(
            question,
            content=messages.KNOWLEDGE_UNAVAILABLE,
            status=AnswerStatus.DEGRADED,
            reliability=Reliability.INSUFFICIENT,
            notice="知识服务暂时不可用，本条回答未经过依据校验。",
        )

    def _empty_result(self, question: Question, interpretation: Interpretation) -> Answer:
        if interpretation.qa_type is QaType.UNKNOWN:
            return self._answer(
                question,
                content=messages.NOT_UNDERSTOOD,
                status=AnswerStatus.INSUFFICIENT,
                reliability=Reliability.INSUFFICIENT,
                notice="未识别出可查询的大健康对象，建议补充具体名称。",
            )
        return self._answer(
            question,
            content=messages.EMPTY_RESULT,
            status=AnswerStatus.INSUFFICIENT,
            reliability=Reliability.INSUFFICIENT,
            notice="知识库中没有对应信息，已如实告知，未做推测。",
        )

    # ---------------------------------------------------------------- 外部查询
    def _polish(
        self, question: Question, evidence: EvidenceBundle, fallback: str, scene: str
    ) -> tuple[str, bool]:
        """让模型把依据组织得更通顺。

        返回 (内容, 是否用了模型)。模型没配、超时、报错、返回空——
        任何一种情况都退回模板回答，用户永远拿到东西（FR-026 / ACC-025）。
        """
        if self._generator is None:
            return fallback, False

        try:
            generated = self._generator.generate(question, evidence.items, scene)
        except Exception:
            logger.exception("回答生成失败，已退回模板回答：%s", question.text)
            return fallback, False

        text = (generated or "").strip()
        return (text, True) if text else (fallback, False)

    @staticmethod
    def _merge_notice(notice: str, used_model: bool) -> str:
        if not used_model:
            return notice
        return f"{notice} {MODEL_NOTICE}".strip() if notice else MODEL_NOTICE

    def _interpret(self, question: Question) -> Interpretation | None:
        """理解问题。词典从图谱来，图谱挂了这里就会失败——返回 None 交给上层降级。"""
        try:
            return self._classifier.classify(question)
        except Exception:
            logger.exception("问题理解失败，实体词典可能不可用：%s", question.text)
            return None

    def _query_knowledge(self, interpretation: Interpretation) -> EvidenceBundle | None:
        """查图谱。返回 None 表示查询本身失败（区别于「查到了但为空」）。"""
        try:
            evidence = self._knowledge.query(interpretation)
        except Exception:
            logger.exception("知识图谱查询失败：%s / %s", interpretation.subject_name, interpretation.qa_type)
            return None

        if not evidence:
            logger.info(
                "图谱无结果：%s / %s（%s）",
                interpretation.subject_name,
                interpretation.qa_type.value,
                interpretation.subject_object.value if interpretation.subject_object else "-",
            )
        return evidence

    def _search_literature(self, question: Question, min_score: float | None = None) -> EvidenceBundle:
        """查文献。没开启、没索引、查询失败，统统当「没有」。"""
        if self._literature is None:
            return EvidenceBundle()
        try:
            items = self._literature.search(question, min_score)
        except Exception:
            logger.exception("文献检索失败，已跳过：%s", question.text)
            return EvidenceBundle()
        return EvidenceBundle(items=items)

    # ------------------------------------------------------------------ 构造
    @staticmethod
    def _answer(
        question: Question,
        *,
        content: str,
        status: AnswerStatus,
        reliability: Reliability,
        notice: str = "",
        evidence: EvidenceBundle | None = None,
    ) -> Answer:
        return Answer(
            answer_id=uuid.uuid4().hex,
            question=question.text,
            content=content,
            status=status,
            reliability=reliability,
            notice=notice,
            evidence=evidence or EvidenceBundle(),
            operator=question.operator or "",
            created_at=datetime.now(),
        )

    def _replay(self, question: Question, cached: CachedAnswer) -> Answer:
        """把算好的结果还原成一次「本次提问」的记录。

        不管这份结果来自 Redis 缓存还是刚才的并发合并，都要重新生成
        answer_id 和时间，否则同一条记录会被写两次、审核时也分不清是谁问的。
        """
        return Answer(
            answer_id=uuid.uuid4().hex,
            question=question.text,
            content=cached.content,
            status=cached.status,
            reliability=cached.reliability,
            notice=cached.notice,
            evidence=EvidenceBundle(items=list(cached.evidence)),
            operator=question.operator or "",
            created_at=datetime.now(),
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

    def _read_cache(self, question: Question) -> CachedAnswer | None:
        if self._cache is None:
            return None
        return self._cache.get(question.cache_key)

    def _write_cache(self, question: Question, answer: Answer) -> None:
        # 只有正常作答才值得缓存；降级和依据不足的回答很快会变化
        if self._cache is None or answer.status is not AnswerStatus.ANSWERED:
            return
        self._cache.put(question.cache_key, CachedAnswer.from_answer(answer))
