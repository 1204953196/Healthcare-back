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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from app.contexts.consultation.domain.model.answer import AnswerStatus, Reliability
from app.contexts.consultation.domain.model.answer_section import AnswerSection
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle
from app.contexts.consultation.domain.model.graph_recall import (
    GraphRecallResult,
    GraphRecallTrace,
)
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.model.retrieval import (
    RetrievalResult,
    RetrievalTrace,
    TopicConstraint,
)
from app.contexts.consultation.domain.port.generator import AnswerGeneratorPort, GenerationUnavailable
from app.contexts.consultation.domain.port.graph_recall import GraphRecallPort
from app.contexts.consultation.domain.port.knowledge import KnowledgeGraphPort
from app.contexts.consultation.domain.port.retriever import RetrieverPort
from app.contexts.consultation.domain.service.answer_composer import (
    AnswerComposer,
    ComposedAnswer,
)
from app.contexts.consultation.domain.service.context_assembler import (
    AssembledContext,
    ContextAssembler,
)
from app.contexts.consultation.domain.service.grounding import GroundingChecker, GroundingReport
from app.contexts.consultation.domain.service.graph_query_policy import graph_query_skip_reason
from app.contexts.consultation.domain.service.intent_rules import asks_for_producer, population_terms
from app.contexts.consultation.domain.service.multi_step import (
    MAX_FOLLOW_UP_ITEMS,
    FollowUpPlan,
    follow_up_interpretation,
    plan_follow_up,
)
from app.contexts.consultation.domain.service.query_planner import QueryPlanner
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import Complexity, ComplexityJudge
from app.contexts.consultation.fallback import messages

logger = logging.getLogger(__name__)

MODEL_NOTICE = "本条回答由模型依据所列编号依据组织，引用编号见 citations，请核对后再对外使用。"

# 生成阶段拿到的「场景」描述。它只影响措辞重点，不参与事实判断
OPEN_SCENE = "开放式咨询（依据为检索到的文献片段）"

# 儿童专用的病名。成人问「口腔溃疡了怎么办」时把「小儿锌缺乏症」列进去，
# 只会让人觉得系统在乱答；用户真在问宝宝时，人群词会命中，这里就不动。
PEDIATRIC_NAME_PREFIXES: tuple[str, ...] = (
    "小儿",
    "婴幼儿",
    "新生儿",
    "儿童",
    "幼儿",
    "婴儿",
)

# 处理建议里「疾病清单」那一段的关系标记（与图谱适配器保持一致）。
# 只对这一段做年龄过滤：科室那一段不可能以「小儿」开头，也不该被动到。
_ADVICE_DISEASE_RELATION = "has_symptom"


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
    # 第二路召回的结果。graph 只放「精确查询」的事实，recall 放「子图召回」的补充，
    # 两者在 context 里合并编号；模板回答只消费精确事实，避免把召回关系写成答案列表。
    recall: GraphRecallResult = field(default_factory=GraphRecallResult)
    recall_kept: int = 0
    # 并列问句（「能治什么病，生产厂商都有谁」）的逐问依据。空表示这句话只问了一件事，
    # 模板作答仍走原来的单问路径；非空时模板按段作答，模型则等每一问都有依据才放行。
    sections: tuple[AnswerSection, ...] = ()
    # 一条依据都没有时的最终结论。非空表示不必再生成，直接返回它
    terminal: RagOutcome | None = None
    # 多步编排的计划。非空表示这次真的发起了第二步查询——组合器靠它把
    # 「以「X」为例」里的 X 对上第二步实际查过饮食的那个疾病（OBS-6）。
    follow_up: FollowUpPlan | None = None

    @property
    def can_generate(self) -> bool:
        return self.terminal is None and bool(self.context)

    @property
    def evidence_total(self) -> int:
        """对外的「依据总数」：翻页池的命中数 + 清单里不参与翻页的条目。

        清单里除了候选疾病，还可能有多步编排第二步的依据、文献摘录、召回补充。
        总数按「用户最终能看到的条数」算，「另有 N 项」才对得上账——
        否则提示说少了 5 条，点开却是空的。
        """
        extra = len(self.context.evidence) - self.retrieval.trace.page_items
        return self.context.known_total + max(0, extra)

    @property
    def sections_complete(self) -> bool:
        """每一问都有依据可答吗？没有就问不满，交给模板逐段说清楚。"""
        return all(section.answered for section in self.sections)


class RagPipeline:
    def __init__(
        self,
        *,
        classifier: QuestionClassifier,
        knowledge: KnowledgeGraphPort,
        composer: AnswerComposer,
        retriever: RetrieverPort | None = None,
        generator: AnswerGeneratorPort | None = None,
        graph_recall: GraphRecallPort | None = None,
        planner: QueryPlanner | None = None,
        assembler: ContextAssembler | None = None,
        grounder: GroundingChecker | None = None,
        complexity: ComplexityJudge | None = None,
        top_k: int = 4,
        min_score: float | None = None,
        mixed_min_score: float | None = None,
        mixed_literature_limit: int = 2,
        # 默认不强制检索：简单问题在图谱答全时跳过；生产装配由 configs 注入
        always_retrieve: bool = False,
        graph_supplement_limit: int = 6,
    ) -> None:
        self._classifier = classifier
        self._knowledge = knowledge
        self._composer = composer
        self._retriever = retriever
        self._generator = generator
        self._graph_recall = graph_recall
        self._planner = planner or QueryPlanner()
        self._assembler = assembler or ContextAssembler()
        self._grounder = grounder or GroundingChecker()
        self._complexity = complexity or ComplexityJudge()
        self._top_k = top_k
        self._min_score = min_score
        self._mixed_min_score = mixed_min_score
        self._mixed_literature_limit = mixed_literature_limit
        self._always_retrieve = always_retrieve
        self._graph_supplement_limit = max(0, int(graph_supplement_limit))

    def configure(
        self,
        *,
        top_k: int | None = None,
        min_score: float | None = None,
        mixed_min_score: float | None = None,
        mixed_literature_limit: int | None = None,
        always_retrieve: bool | None = None,
        graph_supplement_limit: int | None = None,
    ) -> None:
        """管理端热更新检索参数，下一个请求立即使用新值。"""
        if top_k is not None:
            self._top_k = max(1, int(top_k))
        if min_score is not None:
            self._min_score = float(min_score)
        if mixed_min_score is not None:
            self._mixed_min_score = float(mixed_min_score)
        if mixed_literature_limit is not None:
            self._mixed_literature_limit = max(0, int(mixed_literature_limit))
        if always_retrieve is not None:
            self._always_retrieve = bool(always_retrieve)
        if graph_supplement_limit is not None:
            self._graph_supplement_limit = max(0, int(graph_supplement_limit))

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
        content, used_model = self._generate(
            question,
            prep.interpretation,
            prep.context,
            fallback.content,
            sections_complete=prep.sections_complete,
        )
        return self.finish(prep, content=content, used_model=used_model, fallback=fallback)

    # ------------------------------------------------------------ ①②③ 准备
    def prepare(self, question: Question) -> "RagPreparation":
        """理解 → 查图谱 → 检索 → 组装。

        产不出依据时不抛异常，而是把结论放进 terminal——调用方据此决定
        「直接回一句没有资料」还是「继续走生成」。用返回值而不是异常，
        是因为「没资料」是正常业务结果，不该和故障混在同一条通道上。
        """
        interpretation = self._interpret(question)

        # 图谱策略：有些问题看起来能查图，实际图谱答不了（药品不良反应、
        # 孕期饮食、症状问治疗）。先判一次，命中就两路图谱能力都不用，
        # 把问题完整交给向量召回，避免「查到了但答偏」。
        skip_reason = (
            graph_query_skip_reason(question.asked or question.text, interpretation)
            if interpretation is not None
            else ""
        )

        # 第一路（精确）：图谱能答就查。
        # 三种情况必须分开：查到了、查到了但为空、查询本身失败。
        # 第一种能答，第二种该说「没找到」，第三种只能降级。
        #
        # 两路图谱都要走一次 Neo4j 往返，彼此不依赖，所以并发发出：
        # 一次问答的等待时间从「精确 + 召回」变成「两者较慢的那个」。
        graph, graph_failed, recall = self._graph_facts(question, interpretation, skip_reason)

        # 多步问题：第一步（症状→疾病）已有结果，第二步再按该疾病查饮食。
        # 只在这类显式两步问法上触发，单步问题的行为完全不变（TC-031）。
        graph, follow_up, follow_up_count = self._follow_up(question, interpretation, graph)

        # 疾病→用药，且用户明确问到厂商时，给每个药补上生产厂商（第二跳富化）。
        # 只加依据的 note，不改 title/summary，去重键、翻页、接地校验口径都不受影响。
        graph = self._enrich_drug_producers(question, interpretation, graph)

        # 人群限定是本轮的硬约束：从用户原话取值（不是拼接后的检索问句），
        # 避免在「孕妇能吃杏仁吗」里把上一轮的高血压当成主题。
        populations = population_terms(question.asked or question.text)
        graph = self._drop_age_mismatch(graph, interpretation, populations)

        # 并列问句：主问法已查过，其余问法各查一次，逐问留下依据。
        # 放在检索之前，是因为合并后的依据决定「图谱答没答全」，
        # 也就决定这次要不要让文献补。
        sections, graph = self._compound_sections(interpretation, graph)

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
        constraint = TopicConstraint(populations=populations) if populations else None
        merged_graph = self._merge_graph(graph, recall)
        context = self._assembler.assemble(
            merged_graph,
            [c.to_evidence() for c in retrieval.chunks],
            constraint=constraint,
            graph_item_limit=self._graph_item_limit(follow_up),
        )

        # 参与翻页的条数：候选疾病（第一步的结果）才是翻页池里的东西。
        # 第二步的依据、图谱召回补充排在后面，不参与翻页，却占着清单的位置。
        pool_count = len(graph.items) - follow_up_count if graph else 0
        page_items = max(0, min(pool_count, len(context.evidence)))

        # 把「两类来源各贡献几条」写进检索轨迹：回复是否综合了图谱 + 文献，
        # 接口层与前端靠这两个数呈现，不必去猜正文里提没提到。
        # 图谱召回的过程指标也一并带上，答偏时能分清「没召回」和「召回了没用上」。
        recall_kept = _recall_kept_in_context(recall, context)
        recall_reason = recall.trace.reason or _recall_context_reason(
            recall, merged_graph, recall_kept
        )
        retrieval = RetrievalResult(
            chunks=retrieval.chunks,
            trace=replace(
                retrieval.trace,
                graph_count=context.graph_count,
                literature_count=context.literature_count,
                graph_recall=recall.trace.executed,
                graph_recall_candidates=recall.trace.candidates,
                graph_recall_kept=recall_kept,
                graph_entities=recall.trace.entities,
                graph_recall_mode=recall.trace.mode,
                graph_recall_reason=recall_reason,
                graph_recall_ms=recall.trace.elapsed_ms,
                graph_degraded=recall.trace.degraded,
                multi_step=follow_up is not None,
                multi_step_plan=follow_up.describe() if follow_up is not None else "",
                # 参与翻页的只有第一步查到的候选疾病：第二步的依据、召回补充
                # 排在后面，不在翻页池里（落库后「查看更多」靠它换算位置）
                page_items=page_items,
                # 落库后「查看更多」要靠它重建同一次图谱查询：只存问题原文不够，
                # 追问（「还有哪些」）本身点不出实体。
                qa_type=interpretation.qa_type.value if interpretation else "",
                subject_name=interpretation.subject_name if interpretation else "",
                secondary_qa_types=(
                    tuple(qt.value for qt in interpretation.secondary_qa_types)
                    if interpretation
                    else ()
                ),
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
            recall=recall,
            recall_kept=recall_kept,
            sections=sections,
            terminal=terminal,
            follow_up=follow_up,
        )

    def compose_fallback(self, prep: "RagPreparation") -> ComposedAnswer:
        """模板回答。公开出来是给流式链路用的：模型不可用时它就是最终回答。"""
        if prep.sections:
            # 并列问句必须逐段答：某一问答不了时只否掉那一问，不能吞掉另一问的答案
            return self._composer.compose_sections(
                prep.interpretation, prep.sections
            )
        return self._compose_fallback(
            prep.question,
            prep.interpretation,
            prep.context,
            structured=prep.graph,
            graph_only=prep.graph_complete,
            focus=prep.follow_up.disease if prep.follow_up else "",
        )

    # ------------------------------------------------------------ ④ 生成
    def _generate(
        self,
        question: Question,
        interpretation: Interpretation | None,
        context: AssembledContext,
        fallback: str,
        *,
        sections_complete: bool = True,
    ) -> tuple[str, bool]:
        if self._generator is None:
            return fallback, False

        if not sections_complete:
            # 并列问句有一问没有依据：模型只能对着另一半资料作答，实测会写成
            # 「现有资料不足以回答该问题」，把已经能答的那一问也一起否掉。
            # 模板逐段作答反而更准，所以这一种情况不让模型接。
            return fallback, False

        scene = interpretation.qa_type.value if interpretation else OPEN_SCENE
        evidences = self._scene_evidence(interpretation, context)
        if evidences is None:
            # 「怎么办」只剩病名、没有科室：模型拿不到可说的落地信息，
            # 硬让它写只会写回一张病名表。模板那两句（去分诊台 + 就医时机）更准。
            return fallback, False
        try:
            generated = self._generator.generate(question, evidences, scene)
        except GenerationUnavailable as exc:
            logger.info("模型当前不可用，本条走模板回答：%s（%s）", question.text, exc)
            return fallback, False
        except Exception:
            logger.exception("回答生成失败，已退回模板回答：%s", question.text)
            return fallback, False

        text = (generated or "").strip()
        return (text, True) if text else (fallback, False)

    @staticmethod
    def _scene_evidence(
        interpretation: Interpretation | None,
        context: AssembledContext,
    ) -> list[Evidence] | None:
        """送进模型上下文的依据：处理建议只给科室，不给病名。

        提示词里已经写了「不要罗列疾病名」，但上下文里摆着八个病名，
        模型很容易顺手抄一遍——把病名从上下文里拿掉，比反复叮嘱可靠。
        返回 None 表示「没有可让模型说的落地信息」，调用方改走模板回答。
        """
        items = list(context.evidence)
        if interpretation is None or interpretation.qa_type is not QaType.SYMPTOM_ADVICE:
            return items
        actionable = [
            item
            for item in items
            if not (item.verified and item.summary == _ADVICE_DISEASE_RELATION)
        ]
        return actionable or None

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

        grounding = self._check_grounding(content, context) if used_model else None
        reliability = self._settle_reliability(baseline.reliability, context, grounding, used_model)
        notice = self._merge_notice(baseline.notice, used_model, grounding)

        # 只要模板只用了图谱，对外就只挂图谱依据：
        # 「正文说了什么」和「依据挂了几条」必须对得上，否则引用清单会误导人
        reported = context
        if prep.graph_complete and not used_model:
            reported = self._assembler.assemble(
                prep.graph, [], graph_item_limit=self._graph_item_limit(prep.follow_up)
            )

        # 正文不再补「另有 N 项未列出」：模型是自由文本（常只列 8 个），
        # 依据却是上下文里的 30 条，两个条数口径不同，写进正文必然对不上账。
        # 截断状态改由界面横幅表达，且只在确认还点得开时才出现（见 has_more）。

        content = self._apply_boundary(content, prep.interpretation, context, used_model)

        # 对外展示的依据若被收敛成「只有图谱」，轨迹里的来源计数也要跟着收敛，
        # 否则前端会出现「标了 2 条文献、依据列表里却一条都没有」。
        trace = prep.retrieval.trace
        if reported is not context:
            # 依据收敛成「只有精确图谱事实」时，召回条数也要归零，
            # 否则前端会出现「图谱召回进入上下文 3 条、依据列表里却一条没有」。
            trace = replace(
                trace,
                graph_count=reported.graph_count,
                literature_count=reported.literature_count,
                graph_recall_kept=0,
                graph_recall_reason=(
                    trace.graph_recall_reason
                    or "模板回答只使用精确图谱事实，召回事实未计入依据"
                ),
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

    def _graph_facts(
        self,
        question: Question,
        interpretation: Interpretation | None,
        skip_reason: str,
    ) -> tuple[EvidenceBundle | None, bool, GraphRecallResult]:
        """并发取两路图谱依据：精确查询 + 子图召回。

        为什么值得开线程：两路都是一次 Neo4j 网络往返，互不依赖，
        串行执行等于把两次等待相加。实测精确查询 5~20ms、子图召回 10~130ms，
        并发后一次问答少等 10~100ms——在流式回答里这就是首字早出现这么久。

        线程池按请求临时建、两个任务发完立刻回收：常驻池在并发请求下会互相排队，
        反而把延迟叠上去；这里建两个线程的开销远小于一次图数据库往返。
        """
        wants_exact = (
            interpretation is not None and interpretation.is_actionable and not skip_reason
        )

        if not wants_exact:
            # 没有精确查询要发，就别为单个任务建线程池
            return (
                None,
                interpretation is None,
                self._recall_graph(question, interpretation, skip_reason),
            )

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="graph") as pool:
            exact = pool.submit(self._query_graph, interpretation)
            recalled = pool.submit(self._recall_graph, question, interpretation, skip_reason)
            graph, graph_failed = exact.result()
            recall = recalled.result()
        return graph, graph_failed, recall

    # ------------------------------------------------------------ ② 多步编排
    def _follow_up(
        self,
        question: Question,
        interpretation: Interpretation | None,
        graph: EvidenceBundle | None,
    ) -> tuple[EvidenceBundle | None, FollowUpPlan | None, int]:
        """以上一步结果为输入，再查一次图谱（TC-031）。

        失败时不降级整条链路：第二步只是补充，第一步的答案仍然有效。
        返回 (合并后的依据, 计划, 第二步并进来的依据条数)；
        没有触发或查询为空时计划为 None、第二步条数为 0。
        """
        if graph is None or not graph.items:
            return graph, None, 0

        try:
            plan = plan_follow_up(
                question.prompt_text,
                interpretation,
                list(graph.items),
                ranker=self._disease_ranker(),
            )
        except Exception:
            logger.exception("多步编排判定失败，按单步处理：%s", question.text)
            return graph, None, 0
        if plan is None:
            return graph, None, 0

        try:
            extra = self._knowledge.query(follow_up_interpretation(plan))
        except Exception:
            logger.exception("多步编排第二步查询失败，保留第一步结果：%s", plan.describe())
            return graph, None, 0
        if not extra or not extra.items:
            logger.info("多步编排第二步没有查到依据：%s", plan.describe())
            return graph, plan, 0

        merged = EvidenceBundle(
            items=_focus_first(
                list(graph.items),
                list(extra.items[:MAX_FOLLOW_UP_ITEMS]),
                plan.disease,
                plan.relation_label,
            ),
            total=graph.known_total,
        )
        logger.info("多步编排完成：%s（第二步 %s 条）", plan.describe(), len(extra.items))
        return merged, plan, len(extra.items[:MAX_FOLLOW_UP_ITEMS])

    def _graph_item_limit(self, follow_up: FollowUpPlan | None) -> int | None:
        """多步问题要多给图谱事实留几个位置，让第二步的依据进得来。

        疾病清单本来就占满图谱事实的上限（30 条），第二步查到的饮食依据
        排在后面会被整条挤掉——模型看不到它，就只能回答「现有资料没有饮食建议」，
        多步白跑（OBS-6 复测发现）。这里按第二步最多能带回来的条数预留位置：
        疾病一条不少，饮食依据也留得住。

        单步问题返回 None，行为完全不变。
        """
        if follow_up is None:
            return None
        return self._assembler.max_graph_items + MAX_FOLLOW_UP_ITEMS

    def _disease_ranker(self):
        """候选疾病排序器（可选能力）。

        知识源没实现 rank_diseases 时返回 None：多步编排退回「取候选第一个」，
        老行为不变。排序本身失败也只是退回原顺序——它是锦上添花，
        不能因为排序挂了就让整条多步链路跟着挂。
        """
        raw = getattr(self._knowledge, "rank_diseases", None)
        if not callable(raw):
            return None

        def ranker(candidates: list[str], qa_type: QaType) -> list[str]:
            try:
                return list(raw(candidates, qa_type) or [])
            except Exception:
                logger.exception("多步编排候选疾病排序失败，按原顺序处理")
                return []

        return ranker

    def _enrich_drug_producers(
        self,
        question: Question,
        interpretation: Interpretation | None,
        graph: EvidenceBundle | None,
    ) -> EvidenceBundle | None:
        """疾病→用药的答案里，为每个药补上生产厂商（仅当用户问到厂商）。

        触发很克制：只有问答类型是 DISEASE_DRUG、且句子里出现厂商词
        （厂家 / 牌子 / 厂商 …，见 intent_rules.PRODUCER_INTENT_KEYWORDS）时才做
        第二跳；普通「感冒吃什么药」的行为完全不变。

        富化只往依据的 note 上写字段，不改 title/summary——去重键、
        「查看更多」翻页、接地校验的口径都不受影响。老的知识源若没有
        producers_for_drugs 能力就跳过，绝不因此报错或拖垮主答案。
        """
        if graph is None or not graph.items:
            return graph
        if interpretation is None or interpretation.qa_type is not QaType.DISEASE_DRUG:
            return graph
        if not asks_for_producer(question.asked or question.text):
            return graph

        enricher = getattr(self._knowledge, "producers_for_drugs", None)
        if not callable(enricher):
            return graph

        drug_names = [item.title for item in graph.items if item.title]
        try:
            mapping = enricher(drug_names)
        except Exception:
            logger.exception("疾病→用药的厂商补全失败，按无厂商作答：%s", question.text)
            return graph
        if not mapping:
            return graph

        items = [
            replace(item, note=_format_producers(mapping[item.title]))
            if item.title in mapping
            else item
            for item in graph.items
        ]
        return EvidenceBundle(items=items, total=graph.total)

    # ------------------------------------------------------------ ② 并列问句
    def _compound_sections(
        self,
        interpretation: Interpretation | None,
        graph: EvidenceBundle | None,
    ) -> tuple[tuple[AnswerSection, ...], EvidenceBundle | None]:
        """一句话问了几件事，就查几次，并逐问留下依据。

        返回 (分段, 合并后的依据)。单问句原样返回 ((), graph)，行为完全不变。

        第二问查询失败不影响第一问：记一条空分段，由作答层说明「这一问暂时答不了」，
        而不是让整条回答退回「没找到」——第一问的答案是真的，不该被连坐。
        """
        if interpretation is None or not interpretation.is_compound:
            return (), graph

        primary = graph or EvidenceBundle()
        sections = [AnswerSection(qa_type=interpretation.qa_type, evidence=primary)]
        extras: list[Evidence] = []

        for qa_type in interpretation.secondary_qa_types:
            question = interpretation.with_qa_type(qa_type)
            try:
                bundle = self._knowledge.query(question)
            except Exception:
                logger.exception(
                    "并列问句的另一问查询失败：%s / %s", question.subject_name, qa_type.value
                )
                bundle = EvidenceBundle()
            sections.append(AnswerSection(qa_type=qa_type, evidence=bundle))
            extras.extend(bundle.items if bundle else [])

        if not extras:
            return tuple(sections), graph

        # 两问的依据合成一份上下文，模型才能看到全部事实。总数取两问各自命中数之和：
        # 用合并后的条数当总数会把「第二问的 4 条」算成第一问的余量，
        # 界面上那条「另有 K 条」和「查看更多」翻出来的东西就会对不上。
        merged = EvidenceBundle(
            items=[*(primary.items), *extras],
            total=sum(section.evidence.known_total for section in sections),
        )
        return tuple(sections), merged

    # ------------------------------------------------------------ ② 人群过滤
    @staticmethod
    def _drop_age_mismatch(
        graph: EvidenceBundle | None,
        interpretation: Interpretation | None,
        populations: tuple[str, ...],
    ) -> EvidenceBundle | None:
        """症状处理建议里，用户没提孩子就别列「小儿××」。

        为什么只做这一种问答：其它类型是「把命中的都列出来」，少一条就不再是
        完整清单，回答里的「共 N 项」也会跟着错。处理建议本来就是筛选后的
        可读方向，去掉明显不对龄的病名，比多列一条更有用。
        """
        if graph is None or not graph.items or interpretation is None:
            return graph
        if interpretation.qa_type is not QaType.SYMPTOM_ADVICE or populations:
            return graph

        kept = [
            item
            for item in graph.items
            if not (
                item.summary == _ADVICE_DISEASE_RELATION
                and item.title.startswith(PEDIATRIC_NAME_PREFIXES)
            )
        ]
        dropped = len(graph.items) - len(kept)
        if not dropped:
            return graph
        # 总数同步扣减：模板不展示「另有 N 项」，但「查看更多」按它翻页
        return EvidenceBundle(items=kept, total=max(0, graph.known_total - dropped))

    # ------------------------------------------------------------ ② 图谱召回
    def _recall_graph(
        self,
        question: Question,
        interpretation: Interpretation | None,
        skip_reason: str,
    ) -> GraphRecallResult:
        """第二路召回。未启用 / 策略跳过 / 适配器异常，都不影响问答主链路。"""
        if self._graph_recall is None:
            return GraphRecallResult(
                trace=GraphRecallTrace(executed=False, reason="未启用知识图谱召回")
            )
        if skip_reason:
            return GraphRecallResult(
                trace=GraphRecallTrace(executed=False, reason=skip_reason)
            )

        try:
            return self._graph_recall.recall(question, interpretation)
        except Exception:
            # 端口契约要求实现方自己吞异常，这里再兜一层：契约被违反也不能 500
            logger.exception("图谱召回失败，已按「无召回」处理：%s", question.text)
            return GraphRecallResult(
                trace=GraphRecallTrace(executed=True, degraded=True, reason="图谱召回适配器异常")
            )

    def _merge_graph(
        self,
        structured: EvidenceBundle | None,
        recall: GraphRecallResult,
    ) -> EvidenceBundle | None:
        """把精确事实和召回事实合成一份图谱依据。

        合并顺序有讲究：精确查询的答案排在前、且不设条数上限；召回只做补充，
        并受 graph_supplement_limit 约束。原因是两者可信度不同——精确查询回答的是
        「用户明确问的那件事」，召回回答的是「这件事周围还有什么」。补充不能反客为主。
        """
        structured_items = list(structured.items) if structured else []
        if not recall.items:
            return structured

        budget = (
            self._graph_supplement_limit
            if structured_items
            else len(recall.items)
        )
        merged = list(structured_items)
        for item in recall.items:
            if budget <= 0:
                break
            if _is_duplicate_fact(item, structured_items):
                continue
            merged.append(item.evidence)
            budget -= 1

        if len(merged) == len(structured_items):
            return structured
        return EvidenceBundle(
            items=merged,
            total=structured.total if structured is not None else None,
        )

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
        structured: EvidenceBundle | None = None,
        graph_only: bool = False,
        focus: str = "",
    ) -> ComposedAnswer:
        """模板回答。模型不可用时它就是最终答案；可用时它提供可靠性基线。

        graph_only=True 表示「图谱已答全，模板不要再掺文献」：
        这类问题用户要的是一句确定的话，追加一段未核验摘录只会让回答变长变可疑。

        模板只消费「精确查询」的事实（structured），不把子图召回的边当作答案条目：
        「高血压 —症状→ 头晕」适合给模型当上下文，不适合塞进「高血压的症状有：…」的清单。
        没有精确事实、只有召回事实时，退化成「从知识库中查到以下信息」的陈述式回答。
        """
        graph = (
            EvidenceBundle(items=list(structured.items), total=structured.total)
            if structured is not None
            else EvidenceBundle()
        )
        literature = EvidenceBundle() if graph_only else _only_literature(context)

        if graph and literature and interpretation is not None:
            return self._composer.compose_mixed(
                interpretation, graph, literature, focus=focus
            )
        if graph and interpretation is not None:
            return self._composer.compose(interpretation, graph, focus=focus)
        if literature:
            return self._composer.compose_from_literature(question.text, literature)
        recalled = _only_verified(context)
        if recalled and interpretation is not None:
            return self._composer.compose(interpretation, recalled)
        # 只剩未识别但确实有依据的边缘情况：按列表原样呈现
        return self._composer.compose_from_literature(question.text, context.to_bundle())

    # ------------------------------------------------------------ ⑤ 校验与返回
    def _check_grounding(self, content: str, context: AssembledContext) -> GroundingReport | None:
        """接地校验自身故障不能拖垮问答（TC-032 / 需求 12.5）。

        用户已经拿到正文了，校验只是「可靠性定级」的一环。校验器抛异常时
        把结论标成「未校验」，让上层降级为 partial 并提示人工核对——既不让
        一句未经核对的话冒充 supported，也不让整条回答因为校验失败而消失。
        """
        try:
            return self._grounder.check(
                content,
                context.evidence_text(),
                len(context.evidence),
                strict=context.has_literature,
            )
        except Exception:
            logger.exception("依据校验失败，本条结果按「校验未完成」降级：%s", content[:80])
            return GroundingReport.unverified("grounding_checker_raised")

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
        # 校验未完成 ≠ 校验通过：不得保持 supported，最高只能到 partial。
        if grounding is not None and not grounding.checked and reliability is Reliability.SUPPORTED:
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

        # 三种「没有依据」要说三句不同的话：
        #   没听懂        → 引导换问法（用户没给对象）
        #   听懂了但没资料 → 点名对象，说明是数据缺口（不是用户措辞的问题）
        #   检索没成功     → 不能断言「没有资料」，退回中性说法
        if interpretation is None or interpretation.qa_type is QaType.UNKNOWN:
            content = messages.NOT_UNDERSTOOD
        elif retrieval.trace.degraded or not interpretation.subject_name:
            content = messages.EMPTY_RESULT
        else:
            content = messages.NO_DATA_FOR_TOPIC.format(name=interpretation.subject_name)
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
def _format_producers(info: tuple[list[str], int]) -> str:
    """把「厂商名列表 + 该药厂商总数」写成一句人话，挂到药的 note 上。"""
    names, total = info
    text = "生产厂商：" + "、".join(names)
    if total > len(names):
        text += f" 等{total}家"
    return text


def _focus_first(
    disease_items: list, diet_items: list, focus: str, relation_label: str
) -> list:
    """把「第二步实际查过饮食的那个疾病」挪到疾病清单最前面，并给饮食依据标注归属。

    为什么挪到最前：
      - 正文写「以「X」为例」，X 必须是清单里的第一个，否则读者对不上号；
      - 模型侧的提示词要求「按资料顺序写」，第一个疾病才是它默认会配上
        那批食物的那个；不挪的话模型可能把饮食安到清单最后一个病头上。

    为什么给饮食依据标注归属：
      食物本身不带病名，光看清单分不出这批食物是哪个病的（OBS-6）。

    疾病清单内部仍按原顺序（名字序）排第二页及以后的内容，
    「查看更多」翻页照旧按同一套查询走，不会重也不会漏。
    """
    head = [item for item in disease_items if item.title == focus]
    rest = [item for item in disease_items if item.title != focus]
    tagged = [
        replace(item, note=f"「{focus}」{relation_label}") if not item.note else item
        for item in diet_items
    ]
    return [*head, *rest, *tagged]


def _only_verified(context: AssembledContext) -> EvidenceBundle:
    return EvidenceBundle(items=[item for item in context.evidence if item.verified])


def _only_literature(context: AssembledContext) -> EvidenceBundle:
    return EvidenceBundle(items=[item for item in context.evidence if not item.verified])


def _evidence_key(item) -> tuple[str, str]:
    """依据去重键。精确查询和召回可能用不同措辞描述同一条事实，先用
    「标题 + 正文摘要」判完全重复，再用关系语义判等价重复。"""
    return (item.title, item.summary)


def _is_duplicate_fact(item, structured_items: list) -> bool:
    """召回事实是否已经被精确查询答过。

    精确查询的列表型答案形如「title=头晕、summary=has_symptom」；召回边形如
    「target=头晕、relation=has_symptom」。**按目标名判**，不按关系名判：
    关系名在精确查询里已经换成人话（「适应症」「生产厂商」），拿它跟召回的
    英文关系名比永远不相等，结果同一条疾病被答两遍——曾经就是这样：
    24 个疾病 + 4 个厂商 + 6 条重复的召回边，凑成「共 34 项」。
    """
    target = getattr(item, "target", "")
    for evidence in structured_items:
        if target and evidence.title == target:
            return True
        if evidence.title == item.evidence.title and evidence.summary == item.evidence.summary:
            return True
    return False


def _recall_kept_in_context(recall: GraphRecallResult, context: AssembledContext) -> int:
    """召回事实里真正进入上下文的有几条。

    上下文有字符预算和去重，召回候选不一定都留下；这个数直接用来看
    「图谱召回是不是白跑了」，比只报候选数有用。
    """
    if not recall.items:
        return 0
    keys = {_evidence_key(item.evidence) for item in recall.items}
    return sum(1 for item in context.evidence if _evidence_key(item) in keys)


def _recall_context_reason(
    recall: GraphRecallResult,
    merged_graph: EvidenceBundle | None,
    recall_kept: int,
) -> str:
    """召回有候选、却一条没进上下文时，给前端一句可解释的原因。"""
    if not recall.items or recall_kept:
        return ""
    merged_keys = {
        _evidence_key(item) for item in (merged_graph.items if merged_graph else [])
    }
    if any(_evidence_key(item.evidence) in merged_keys for item in recall.items):
        return "上下文预算不足，召回事实未进入"
    return "召回事实与精确查询重复，已去重"
