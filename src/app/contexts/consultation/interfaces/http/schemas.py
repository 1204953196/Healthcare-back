"""请求 / 响应模型。

放在接口层而不是领域层：它们是「传输格式」，会随前端需求变，
而领域模型只随业务规则变。两者分开，改接口就不会牵动业务。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class DependencyHealth(BaseModel):
    name: str = Field(description="依赖名称")
    healthy: bool = Field(description="是否可用")
    detail: str = Field(default="", description="不可用时的简短原因")


class HealthResponse(BaseModel):
    service: str
    version: str
    env: str
    status: Literal["ok", "degraded", "down"] = Field(
        description="ok=全部正常；degraded=增强能力有故障但问答可用；down=问答主链路不可用",
    )
    dependencies: list[DependencyHealth]


class ErrorResponse(BaseModel):
    """统一错误响应。刻意只给 code + message，不带技术细节（ACC-031）。"""

    code: str
    message: str


# --------------------------------------------------------------------------- #
# 问答
# --------------------------------------------------------------------------- #
class AskRequest(BaseModel):
    # 刻意不加 min_length：空串要落到领域层，由 Question 统一给出「请输入问题」的
    # 人话提示；加在这里会被 FastAPI 拦成 422「请求参数格式不正确」，与需求不符。
    question: str = Field(max_length=500, description="咨询人员输入的自然语言问题")
    operator: str = Field(default="", max_length=64, description="提问的咨询人员，当前版本可留空")


class EvidenceItem(BaseModel):
    kind: str = Field(description="依据类型：知识图谱 / 医学文献 / 业务规则")
    title: str = Field(description="依据标题，例如某个症状名")
    summary: str = Field(default="", description="依据摘要")
    source: str = Field(default="", description="来源标识，便于追溯")
    page: int = Field(default=0, description="文献页码（仅文献类）")
    score: float = Field(default=0.0, description="检索相关性 0~1（仅文献类）")
    verified: bool = Field(default=True, description="是否属于结构化核验过的事实")


class CitationItem(BaseModel):
    """正文里的 [n] 指向哪条依据。

    RAG 的「可核对」就落在这里：咨询人员看到回答中的 [2]，
    可以直接跳到 index=2 的依据上，不用去猜模型从哪段话编出来的。
    """

    index: int = Field(description="引用编号，与正文中的 [n] 一致")
    title: str
    source: str = ""
    kind: str = ""
    page: int = 0
    score: float = 0.0
    chunk_id: str = Field(default="", description="知识块标识，可据此回查原文")
    verified: bool = False


class RetrievalInfo(BaseModel):
    """检索阶段发生了什么。答错时靠它区分「没检索到」和「检索到了但没用好」。"""

    executed: bool = Field(default=False, description="本次是否真的执行了检索")
    reason: str = Field(default="", description="未执行或降级的原因")
    candidates: int = Field(default=0, description="召回候选数")
    kept: int = Field(default=0, description="进入上下文的块数")
    top_score: float = Field(default=0.0, description="最高相关性")
    index_version: str = Field(default="", description="索引版本指纹")
    elapsed_ms: int = Field(default=0, description="检索耗时（毫秒）")
    degraded: bool = Field(default=False, description="检索是否降级（失败但未中断问答）")
    cached: bool = Field(default=False, description="本次结果是否来自缓存")
    # —— 混合检索与双来源 ——
    mode: str = Field(default="dense", description="检索模式：hybrid=dense+BM25 双路 / dense=仅向量")
    dense_weight: float = Field(default=0.0, description="dense 路融合权重")
    sparse_weight: float = Field(default=0.0, description="BM25 sparse 路融合权重")
    # 融合与稀疏名额：由 recall@k 标定，随检索 trace 透出，便于核对「为什么选中这几块」。
    # 都带默认值，历史记录（没有这些字段）也能正常反序列化。
    fusion: str = Field(default="", description="融合算法：weighted / rrf / none（单路）")
    rrf_k: int = Field(default=0, description="RRF 常数，仅 fusion=rrf 时有效")
    sparse_reserved: int = Field(default=0, description="本次实际用掉的 BM25 独有命中保底名额")
    graph_count: int = Field(default=0, description="进入回答上下文的图谱依据条数")
    literature_count: int = Field(default=0, description="进入回答上下文的 PDF 文献依据条数")
    # —— 知识图谱召回（第二路召回）——
    graph_recall: bool = Field(default=False, description="本次是否执行了图谱召回")
    graph_recall_candidates: int = Field(default=0, description="图谱召回的候选事实数")
    graph_recall_kept: int = Field(default=0, description="图谱召回实际进入上下文的条数")
    graph_entities: list[str] = Field(default_factory=list, description="本轮链接到的图谱实体")
    graph_recall_mode: str = Field(default="", description="subgraph / path / subgraph+path / none")
    graph_recall_reason: str = Field(default="", description="未召回或降级的原因")
    graph_recall_ms: int = Field(default=0, description="图谱召回耗时（毫秒）")
    graph_degraded: bool = Field(default=False, description="图谱召回是否降级（失败但未中断问答）")
    # —— 多步编排 ——
    multi_step: bool = Field(default=False, description="是否在第一次查询后基于其结果发起了第二次查询")
    multi_step_plan: str = Field(default="", description="多步计划的人类可读描述")


class GroundingInfo(BaseModel):
    """生成结果的接地校验结论。"""

    verdict: Literal["grounded", "weak", "ungrounded"] = Field(description="与依据的对应强度")
    cited: list[int] = Field(default_factory=list, description="有效的引用编号")
    invalid: list[int] = Field(default_factory=list, description="越界/编造的引用编号")
    unsupported_numbers: list[str] = Field(default_factory=list, description="依据中找不到的数值")
    overlap: float = Field(default=0.0, description="回答与上下文的字面重合度")
    checked: bool = Field(default=True, description="依据校验是否完整执行；false 表示校验未完成")


class AskResponse(BaseModel):
    answer_id: str
    question: str
    answer: str = Field(description="系统组织的回答，供咨询人员参考")
    answer_status: Literal["answered", "insufficient", "degraded", "failed"] = Field(
        description="answered=正常作答；insufficient=依据不足；degraded=降级作答；failed=失败",
    )
    reliability: Literal["supported", "partial", "insufficient"] = Field(
        description="依据可靠性：supported 有支撑；partial 部分支撑；insufficient 依据不足",
    )
    notice: str = Field(default="", description="给咨询人员看的提示，例如「依据不足，请核实」")
    evidence: list[EvidenceItem] = Field(default_factory=list, description="回答所依据的事实")
    evidence_total: int = Field(
        default=0,
        description="知识图谱真实命中总数；大于 len(evidence) 表示依据被截断",
    )
    evidence_truncated: bool = Field(
        default=False, description="依据是否被截断（前端据此显示「查看更多」）"
    )
    citations: list[CitationItem] = Field(
        default_factory=list, description="正文引用编号到依据的映射"
    )
    retrieval: RetrievalInfo = Field(
        default_factory=RetrievalInfo, description="检索阶段执行情况"
    )
    grounding: GroundingInfo | None = Field(default=None, description="生成结果的接地校验")
    answer_source: Literal["template", "model"] = Field(
        default="template", description="正文由模板组织还是由模型生成"
    )
    needs_human_check: bool = Field(description="是否建议人工重点核对")
    created_at: datetime


# --------------------------------------------------------------------------- #
# 会话（多轮助手）
# --------------------------------------------------------------------------- #
class TurnItem(BaseModel):
    """会话里的一轮问答。

    和 AskResponse 的区别：多了会话内的序号和「是否中断」。
    """

    answer_id: str
    turn_index: int = Field(description="会话内序号，从 1 开始")
    question: str
    answer: str
    answer_status: Literal["answered", "insufficient", "degraded", "failed"]
    reliability: Literal["supported", "partial", "insufficient"]
    notice: str = ""
    evidence: list[EvidenceItem] = Field(default_factory=list)
    evidence_total: int = 0
    evidence_truncated: bool = False
    citations: list[CitationItem] = Field(default_factory=list)
    retrieval: RetrievalInfo = Field(default_factory=RetrievalInfo)
    grounding: GroundingInfo | None = None
    answer_source: Literal["template", "model"] = "template"
    needs_human_check: bool = False
    interrupted: bool = Field(default=False, description="是否为流式中断留下的半截回答")
    created_at: datetime


class AnswerEvidencePage(BaseModel):
    """一条回答被截断的依据翻页结果，供前端「查看更多」。"""

    answer_id: str
    total: int = Field(description="知识图谱真实命中总数，与 items 条数无关")
    offset: int = Field(description="本页起点，从 0 开始")
    limit: int = Field(description="本页最多返回条数")
    items: list[EvidenceItem] = Field(default_factory=list)


class ConversationSummary(BaseModel):
    conversation_id: str
    title: str
    operator: str = ""
    turn_count: int = 0
    last_question: str = ""
    created_at: datetime
    updated_at: datetime


class ConversationDetail(ConversationSummary):
    turns: list[TurnItem] = Field(default_factory=list)


class ConversationList(BaseModel):
    total: int
    items: list[ConversationSummary]


class CreateConversationRequest(BaseModel):
    operator: str = Field(default="", max_length=64, description="发起人，当前无账号体系")
    title: str = Field(default="", max_length=60, description="留空则用第一条问题自动生成")


class RenameConversationRequest(BaseModel):
    title: str = Field(min_length=1, max_length=60)


class SendMessageRequest(BaseModel):
    # 同上：空串交回领域层，流式链路会把它作为 error 事件返回，而不是 422 通用提示。
    question: str = Field(max_length=500, description="本轮问题，可以是「那孕妇能吃吗」这类追问")
    operator: str = Field(default="", max_length=64)
