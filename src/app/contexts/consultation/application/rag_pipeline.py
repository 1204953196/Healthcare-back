"""应用层：RAG 主管道。

把「检索增强生成」拆成五个可单独验证的阶段，按固定顺序执行：

    ① 理解问题      classify → Interpretation（认出实体与意图）
    ② 检索          plan(查询改写) → retrieve(向量 + 词法) → 候选块
    ③ 上下文组装    graph + chunks → 去重/限额/排序/编号 → AssembledContext
    ④ 生成          grounded prompt（带编号依据 + 引用协议）→ 回答
    ⑤ 结果校验与返回 grounding check → 可靠性定级 + 引用清单 + 检索轨迹

和改造前最大的区别：**检索是主链路，不再是兜底分支。**
以前只有「图谱查空」或「复杂度=复杂」才去查向量库，图谱答得上就完全跳过——
那本质上是「知识图谱问答 + 临时查一下文献」，不是 RAG。现在每次提问都会检索，
检索结果参与上下文组装；图谱事实与文献块在同一个上下文里分层标注，
由生成阶段统一消费。

另一处关键变化：**阶段之间传递的是结构化的上下文，不是拼好的字符串。**
这样模板回答、模型回答、接地校验、对外引用清单用的是同一份依据，
不会出现「正文引了 3 段、依据却挂了 5 条」这类对不上的问题。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace

from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.model.retrieval import RetrievalResult, RetrievalTrace
from app.contexts.consultation.domain.port.generator import AnswerGeneratorPort, GenerationUnavailable
from app.contexts.consultation.domain.port.knowledge import KnowledgeGraphPort
from app.contexts.consultation.domain.port.retriever import RetrieverPort
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer, ComposedAnswer
from app.contexts.consultation.domain.service.context_assembler import (
    AssembledContext,
    ContextAssembler,
)
from app.contexts.consultation.domain.service.grounding import GroundingChecker, GroundingReport
from app.contexts.consultation.domain.service.query_planner import QueryPlanner
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import Complexity, ComplexityJudge
from app.contexts.consultation.fallback import messages

logger = logging.getLogger(__name__)

MODEL_NOTICE = "本条回答由模型依据所列编号依据组织，引用编号见 citations，请核对后再对外使用。"

# 生成阶段拿到的「场景」描述。它只影响措辞重点，不参与事实判断
OPEN_SCENE = "开放式咨询（依据为检索到的文献片段）"


@dataclass(frozen=True)
class RagOutcome:
    """管道产出。构造 Answer 需要的材料都在这里，但不含 id / 提问人 / 时间。"""

    content: str
    status: AnswerStatus
    reliability: Reliability
    notice: str = ""
    context: AssembledContext = field(default_factory=AssembledContext)
    trace: RetrievalTrace = field(default_factory=RetrievalTrace)
    grounding: GroundingReport | None = None
    used_model: bool = False
    stage: str = ""  # 走的是哪条分支，给日志和评测用

    @property
    def evidence(self) -> EvidenceBundle:
        return self.context.to_bundle()


@dataclass(frozen=True)
class RagPreparation:
    """准备阶段的产出：依据已经就位，正文还没生成。

    抽这个结构出来是为了流式：检索、组装、图谱查询都必须先完成，
    用户才能看到「正在依据什么作答」；而生成要边写边推。
    两者之间就是这份快照。
    """

    question: Question
    interpretation: Interpretation | None
    graph: EvidenceBundle | None
    graph_failed: bool
    complexity: Complexity
    retrieval: RetrievalResult
    context: AssembledContext
    graph_complete: bool = False
    # 一条依据都没有时的最终结论。非空表示不必再生成，直接返回它
    terminal: RagOutcome | None = None

    @property
    def can_generate(self) -> bool:
        return self.terminal is None and bool(self.context)


class RagPipeline:
    def __init__(
        self,
        *,
        classifier: QuestionClassifier,
        knowledge: KnowledgeGraphPort,
        composer: AnswerComposer,
        retriever: RetrieverPort | None = None,
        generator: AnswerGeneratorPort | None = None,
        planner: QueryPlanner | None = None,
        assembler: ContextAssembler | None = None,
        grounder: GroundingChecker | None = None,
        complexity: ComplexityJudge | None = None,
        top_k: int = 4,
        min_score: float | None = None,
        mixed_min_score: float | None = None,
        mixed_literature_limit: int = 2,
        always_retrieve: bool = True,
    ) -> None:
        self._classifier = classifier
        self._knowledge = knowledge
        self._composer = composer
        self._retriever = retriever
        self._generator = generator
        self._planner = planner or QueryPlanner()
        self._assembler = assembler or ContextAssembler()
        self._grounder = grounder or GroundingChecker()
        self._complexity = complexity or ComplexityJudge()
        self._top_k = top_k
        self._min_score = min_score
        self._mixed_min_score = mixed_min_score
        self._mixed_literature_limit = mixed_literature_limit
        self._always_retrieve = always_retrieve

    # ------------------------------------------------------------------ 主流程
    def run(self, question: Question) -> RagOutcome:
        """一次性跑完五个阶段，返回完整结论。

        流式链路不走这里，而是把它拆成 prepare →（边生成边推送）→ finish
        三步调用——拆出来的原因只有一个：检索和接地校验都需要看到完整文本，
        而流式输出的价值恰恰在于「不等完整文本」。所以「生成」这一段被让出来，
        前后两端（准备、校验）仍然是同一份代码。
        """
        prep = self.prepare(question)
        if prep.terminal is not None:
            return prep.terminal

        fallback = self.compose_fallback(prep)
        content, used_model = self._generate(question, prep.interpretation, prep.context, fallback.content)
        return self.finish(prep, content=content, used_model=used_model, fallback=fallback)

    # ------------------------------------------------------------ ①②③ 准备
    def prepare(self, question: Question) -> "RagPreparation":
        """理解 → 查图谱 → 检索 → 组装。

        产不出依据时不抛异常，而是把结论放进 terminal——调用方据此决定
        「直接回一句没有资料」还是「继续走生成」。用返回值而不是异常，
        是因为「没资料」是正常业务结果，不该和故障混在同一条通道上。
        """
        interpretation = self._interpret(question)

        # 结构化事实：图谱能答就查。
        # 三种情况必须分开：查到了、查到了但为空、查询本身失败。
        # 第一种能答，第二种该说「没找到」，第三种只能降级。
        graph: EvidenceBundle | None = None
        graph_failed = interpretation is None  # 连实体词典都取不到 = 图谱不可用
        if interpretation is not None and interpretation.is_actionable:
            graph, graph_failed = self._query_graph(interpretation)

        # 检索：RAG 的主链路，无论图谱是否命中都执行
        complexity = (
            self._complexity.judge(interpretation, question.text)
            if interpretation is not None
            else Complexity.OPEN
        )
        retrieval = self._retrieve(question, interpretation, graph, complexity)

        # 组装：图谱事实（已核验）+ 文献块（未核验）分层进入同一份上下文。
        # 两类依据共用一份编号清单，生成阶段拿到的是「已经综合好的」上下文，
        # 而不是让模型自己去合并两路结果。
        context = self._assembler.assemble(graph, [c.to_evidence() for c in retrieval.chunks])

        # 把「两类来源各贡献几条」写进检索轨迹：回复是否综合了图谱 + 文献，
        # 接口层与前端靠这两个数呈现，不必去猜正文里提没提到。
        retrieval = RetrievalResult(
            chunks=retrieval.chunks,
            trace=replace(
                retrieval.trace,
                graph_count=context.graph_count,
                literature_count=context.literature_count,
            ),
        )

        terminal = None
        if not context:
            terminal = self._empty_outcome(question, interpretation, graph_failed, retrieval)

        return RagPreparation(
            question=question,
            interpretation=interpretation,
            graph=graph,
            graph_failed=graph_failed,
            complexity=complexity,
            retrieval=retrieval,
            context=context,
            graph_complete=bool(graph) and complexity is Complexity.SIMPLE,
            terminal=terminal,
        )

    def compose_fallback(self, prep: "RagPreparation") -> ComposedAnswer:
        """模板回答。公开出来是给流式链路用的：模型不可用时它就是最终回答。"""
        return self._compose_fallback(
            prep.question,
            prep.interpretation,
            prep.context,
            graph_only=prep.graph_complete,
        )

    # ------------------------------------------------------------ ④ 生成
    def _generate(
        self,
        question: Question,
        interpretation: Interpretation | None,
        context: AssembledContext,
        fallback: str,
    ) -> tuple[str, bool]:
        if self._generator is None:
            return fallback, False

        scene = interpretation.qa_type.value if interpretation else OPEN_SCENE
        try:
            generated = self._generator.generate(question, list(context.evidence), scene)
        except GenerationUnavailable as exc:
            logger.info("模型当前不可用，本条走模板回答：%s（%s）", question.text, exc)
            return fallback, False
        except Exception:
            logger.exception("回答生成失败，已退回模板回答：%s", question.text)
            return fallback, False

        text = (generated or "").strip()
        return (text, True) if text else (fallback, False)

    # ------------------------------------------------------------ ⑤ 校验与返回
    def finish(
        self,
        prep: "RagPreparation",
        *,
        content: str,
        used_model: bool,
        fallback: ComposedAnswer | None = None,
    ) -> RagOutcome:
        """把「已经拿到的正文」收尾：接地校验、可靠性定级、引用清单、边界提示。

        流式链路在生成结束后调它，此时正文已经推给用户了。接地校验的结论
        没法改变已上屏的文字，但能改变可靠性定级和提示语——这正是它存在的目的：
        让咨询人员知道这段话该不该直接拿去用。
        """
        context = prep.context
        baseline = fallback or self.compose_fallback(prep)

        grounding = (
            self._grounder.check(
                content,
                context.evidence_text(),
                len(context.evidence),
                strict=context.has_literature,
            )
            if used_model
            else None
        )
        reliability = self._settle_reliability(baseline.reliability, context, grounding, used_model)
        notice = self._merge_notice(baseline.notice, used_model, grounding)
        content = self._apply_boundary(content, prep.interpretation, context, used_model)

        # 只要模板只用了图谱，对外就只挂图谱依据：
        # 「正文说了什么」和「依据挂了几条」必须对得上，否则引用清单会误导人
        reported = context
        if prep.graph_complete and not used_model:
            reported = self._assembler.assemble(prep.graph, [])

        # 对外展示的依据若被收敛成「只有图谱」，轨迹里的来源计数也要跟着收敛，
        # 否则前端会出现「标了 2 条文献、依据列表里却一条都没有」。
        trace = prep.retrieval.trace
        if reported is not context:
            trace = replace(
                trace,
                graph_count=reported.graph_count,
                literature_count=reported.literature_count,
            )

        status = (
            AnswerStatus.ANSWERED
            if reliability is not Reliability.INSUFFICIENT
            else AnswerStatus.INSUFFICIENT
        )
        return RagOutcome(
            content=content,
            status=status,
            reliability=reliability,
            notice=notice,
            context=reported,
            trace=trace,
            grounding=grounding,
            used_model=used_model,
            stage=self._stage_of(prep.interpretation, context, used_model),
        )

    # ------------------------------------------------------------ ① 理解
    def understand(self, question: Question) -> Interpretation | None:
        """只做问题理解，不查图谱。

        公开出来是给多轮编排用的：追问有没有点出自己的对象，决定了要不要
        把上一轮的主题补上去（见 ChatTurn._question）。
        """
        return self._interpret(question)

    def _interpret(self, question: Question) -> Interpretation | None:
        try:
            return self._classifier.classify(question)
        except Exception:
            logger.exception("问题理解失败，实体词典可能不可用：%s", question.text)
            return None

    def _query_graph(self, interpretation: Interpretation) -> tuple[EvidenceBundle | None, bool]:
        """返回 (依据, 是否查询失败)。失败与「查到空」不是一回事。"""
        try:
            return self._knowledge.query(interpretation), False
        except Exception:
            logger.exception("知识图谱查询失败：%s / %s", interpretation.subject_name, interpretation.qa_type)
            return None, True

    # ------------------------------------------------------------ ② 检索
    def _retrieve(
        self,
        question: Question,
        interpretation: Interpretation | None,
        graph: EvidenceBundle | None,
        complexity: Complexity,
    ) -> RetrievalResult:
        if self._retriever is None:
            return RetrievalResult(trace=RetrievalTrace(executed=False, reason="未启用文献检索"))

        policy = self._policy(graph, complexity)
        if policy is None:
            return RetrievalResult(trace=RetrievalTrace(executed=False, reason="图谱已给出完整答案，按配置跳过检索"))

        query = self._planner.plan(
            question,
            interpretation,
            top_k=self._top_k,
            min_score=policy["min_score"],
        )
        started = time.perf_counter()
        try:
            result = self._retriever.retrieve(query)
        except Exception:
            # 端口契约要求实现方自己吞掉异常，这里再兜一层：契约被违反也不能 500
            logger.exception("检索失败，已按「无召回」处理：%s", question.text)
            return RetrievalResult(
                trace=RetrievalTrace(
                    executed=True,
                    reason="检索适配器抛出异常",
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                    degraded=True,
                )
            )

        capped = self._cap_literature(result.chunks, policy["limit"])
        if len(capped) != len(result.chunks):
            result = RetrievalResult(chunks=capped, trace=replace(result.trace, kept=len(capped)))
        return result

    def _policy(self, graph: EvidenceBundle | None, complexity: Complexity) -> dict | None:
        """决定「这次要不要检索、门槛多严、最多用几段」。

        两种情境，参数不该一样：

            图谱有内容（文献是补充/补全）→ 门槛更严、条数更少。
                混合作答里图谱已经给了主体，文献不够贴题就该整条不加，
                而不是塞一段勉强沾边的内容凑数（FR-022 / FR-024）。

            图谱没内容（文献就是全部答案）→ 用常规门槛、按 top_k 取。
                这时候卡得太狠，等于把唯一的信息源也关掉。
        """
        if not graph:
            return {"min_score": self._min_score, "limit": self._top_k}

        if complexity is Complexity.SIMPLE and not self._always_retrieve:
            return None  # 显式关闭「图谱答全仍检索」的过渡开关
        return {"min_score": self._mixed_min_score, "limit": self._mixed_literature_limit}

    @staticmethod
    def _cap_literature(chunks: tuple, limit: int) -> tuple:
        return tuple(chunks[: max(1, limit)])

    # ------------------------------------------------------------ ③ 组装 / ④ 生成
    def _compose_fallback(
        self,
        question: Question,
        interpretation: Interpretation | None,
        context: AssembledContext,
        *,
        graph_only: bool = False,
    ) -> ComposedAnswer:
        """模板回答。模型不可用时它就是最终答案；可用时它提供可靠性基线。

        graph_only=True 表示「图谱已答全，模板不要再掺文献」：
        这类问题用户要的是一句确定的话，追加一段未核验摘录只会让回答变长变可疑。
        """
        graph = _only_verified(context)
        literature = EvidenceBundle() if graph_only else _only_literature(context)

        if graph and literature and interpretation is not None:
            return self._composer.compose_mixed(interpretation, graph, literature)
        if graph and interpretation is not None:
            return self._composer.compose(interpretation, graph)
        if literature:
            return self._composer.compose_from_literature(question.text, literature)
        # 只剩未识别但确实有依据的边缘情况：按列表原样呈现
        return self._composer.compose_from_literature(question.text, context.to_bundle())

    # ------------------------------------------------------------ ⑤ 校验与返回
    def _settle_reliability(
        self,
        baseline: Reliability,
        context: AssembledContext,
        grounding: GroundingReport | None,
        used_model: bool,
    ) -> Reliability:
        """可靠性只降不升——这是有意的单向阀门。

        什么情况下才降？
            模型改写过、且上下文里混入了未核验的文献 → 最高 partial。
                因为此时无法证明模型只用了图谱事实。
            接地校验判定 ungrounded → 最高 partial。
        模板回答不受影响：模板逐字复述依据，它说 supported 就是真 supported。
        """
        reliability = baseline
        if used_model and context.has_literature and reliability is Reliability.SUPPORTED:
            reliability = Reliability.PARTIAL
        if grounding is not None and grounding.verdict == "ungrounded":
            reliability = Reliability.PARTIAL if reliability is Reliability.SUPPORTED else reliability
        return reliability

    @staticmethod
    def _merge_notice(
        notice: str,
        used_model: bool,
        grounding: GroundingReport | None,
    ) -> str:
        parts = [notice] if notice else []
        if used_model:
            parts.append(MODEL_NOTICE)
        if grounding is not None:
            extra = grounding.notice()
            if extra:
                parts.append(extra)
        return " ".join(dict.fromkeys(p.strip() for p in parts if p.strip()))

    def _apply_boundary(
        self,
        content: str,
        interpretation: Interpretation | None,
        context: AssembledContext,
        used_model: bool,
    ) -> str:
        """合规边界提示：用药类问答与任何含文献内容的回答都必须带上。"""
        if not used_model:
            return content  # 模板已经自己带好了，重复加会叠两遍
        if context.has_literature:
            return self._composer.ensure_boundary(content)
        if interpretation is not None:
            return self._composer.with_boundary(content, interpretation.qa_type)
        return content

    def _empty_outcome(
        self,
        question: Question,
        interpretation: Interpretation | None,
        graph_failed: bool,
        retrieval: RetrievalResult,
    ) -> RagOutcome:
        """一条依据都没有：要么服务不可用，要么确实没资料。这两件事必须分开说。

        判定顺序是有讲究的：先看「是不是坏了」，再看「是不是没问到点上」。
        反过来会把「图谱挂了」说成「没找到对应信息」，用户会以为是我们数据不全，
        运维也不会收到任何信号。
        """
        if graph_failed:
            reason = (
                "文献检索也不可用"
                if retrieval.trace.degraded or not retrieval.trace.executed
                else "文献中同样没有命中"
            )
            return RagOutcome(
                content=messages.KNOWLEDGE_UNAVAILABLE,
                status=AnswerStatus.DEGRADED,
                reliability=Reliability.INSUFFICIENT,
                notice=f"知识服务暂时不可用（图谱查询失败，{reason}），本条回答未经依据校验。",
                trace=retrieval.trace,
                stage="degraded",
            )

        if retrieval.trace.degraded:
            notice = "文献检索暂时不可用，本条回答未获得文献依据，请重点核对。"
        elif interpretation is None or interpretation.qa_type is QaType.UNKNOWN:
            notice = "未识别出可查询的大健康对象，建议补充具体名称。"
        else:
            notice = "知识库中没有对应信息，已如实告知，未做推测。"

        content = (
            messages.NOT_UNDERSTOOD
            if interpretation is None or interpretation.qa_type is QaType.UNKNOWN
            else messages.EMPTY_RESULT
        )
        return RagOutcome(
            content=content,
            status=AnswerStatus.INSUFFICIENT,
            reliability=Reliability.INSUFFICIENT,
            notice=notice,
            trace=retrieval.trace,
            stage="insufficient",
        )

    @staticmethod
    def _stage_of(
        interpretation: Interpretation | None,
        context: AssembledContext,
        used_model: bool,
    ) -> str:
        sources = "+".join(
            name for name, flag in (("graph", context.has_graph), ("literature", context.has_literature)) if flag
        ) or "empty"
        scene = interpretation.qa_type.value if interpretation else "open"
        return f"{sources}:{scene}:{'model' if used_model else 'template'}"


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #
def _only_verified(context: AssembledContext) -> EvidenceBundle:
    return EvidenceBundle(items=[item for item in context.evidence if item.verified])


def _only_literature(context: AssembledContext) -> EvidenceBundle:
    return EvidenceBundle(items=[item for item in context.evidence if not item.verified])
