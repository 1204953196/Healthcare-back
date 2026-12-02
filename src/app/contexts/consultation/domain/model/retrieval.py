"""检索结果（Retrieval）——值对象。

RAG 的第一性要求是「可追溯」：回答里的每一句话，都要能落回某个知识块。
所以检索结果不能只是「一段文本」，而必须是一个带身份、带分数、带出处的块：

    chunk_id   稳定标识。切片规则不变时，同一个块永远是同一个 id，
               回答里的引用、评测集、增量更新都靠它对齐。
    doc_id     文档标识。用来做「同一篇最多取几条」，避免一段话被切成
               四块后占满整个上下文。
    score      融合分数（向量相似度 + 词法覆盖），0~1，可直接做门槛判断。

为什么把「有没有真的检索」单独记成 RetrievalTrace？因为检索失败和检索到 0 条
在业务上完全不同：前者该提示「资料服务暂时不可用」，后者该说「没有找到」。
以前两者都返回空列表，接口层根本分不清，用户只能看到一句笼统的「没找到」。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind


@dataclass(frozen=True)
class RetrievedChunk:
    """一个命中的知识块。"""

    chunk_id: str
    doc_id: str
    doc_title: str
    page: int
    text: str
    score: float  # 融合后的相关性，0~1，越大越相关（hybrid 模式为 RRF/加权融合分归一化）
    vector_score: float = 0.0  # 原始向量相似度（dense 路），门槛判断始终用它
    sparse_score: float = 0.0  # BM25 稀疏检索原始分（sparse 路），用于诊断与融合
    lexical_score: float = 0.0  # 词法覆盖率，专治药品名/检查名这类精确匹配
    sparse_only: bool = False  # 仅由 BM25 路命中、dense 路没召回（稀疏名额的候选）
    expanded: bool = False  # 是否由相邻块扩展带进来（分数继承锚点块）

    @property
    def source_label(self) -> str:
        return f"{self.doc_title}（第 {self.page} 页）" if self.page else self.doc_title

    def to_evidence(self) -> Evidence:
        """转成对外的依据。文本保持完整，截断交给组装阶段统一做。"""
        return Evidence(
            kind=EvidenceKind.LITERATURE,
            title=self.source_label,
            summary=self.text,
            source=self.doc_title,
            chunk_id=self.chunk_id,
            page=self.page,
            score=round(self.score, 4),
            verified=False,  # 文献是「未核验资料」，和图谱事实必须能区分开
        )


@dataclass(frozen=True)
class RetrievalQuery:
    """一次检索请求。

    text 是「改写后」的检索串，original 保留原问题用于日志对账。
    terms 是给词法重排用的关键词——中文短问题过一遍向量模型，
    往往不如「药品名是否原样出现」这种硬匹配可靠。
    """

    text: str
    original: str
    top_k: int = 4
    min_score: float | None = None
    terms: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.text.strip()


@dataclass(frozen=True)
class RetrievalTrace:
    """这次检索到底发生了什么。给运维和评测看，不参与回答内容。"""

    executed: bool = False
    reason: str = ""  # 未执行 / 降级的原因，人类可读
    candidates: int = 0  # 召回候选数（过滤前）
    kept: int = 0  # 通过门槛、真正进入上下文的块数
    top_score: float = 0.0
    index_version: str = ""
    elapsed_ms: int = 0
    degraded: bool = False
    # —— 混合检索过程信息 ——
    # hybrid = dense 向量 + BM25 sparse 双路；dense = 单路向量（旧索引自动回退）
    mode: str = "dense"
    dense_weight: float = 0.0
    sparse_weight: float = 0.0
    # 融合算法与稀疏名额（recall@k 标定结果）。rrf = 倒数排名融合，weighted = min-max 加权
    fusion: str = "weighted"
    rrf_k: int = 0
    sparse_reserved: int = 0  # 本轮实际由稀疏名额保留下来的块数
    # 本次进入回答上下文的两类依据条数。回答是否「综合两类来源」看这两个数。
    graph_count: int = 0
    literature_count: int = 0

    def as_dict(self) -> dict:
        return {
            "executed": self.executed,
            "reason": self.reason,
            "candidates": self.candidates,
            "kept": self.kept,
            "top_score": round(self.top_score, 4),
            "index_version": self.index_version,
            "elapsed_ms": self.elapsed_ms,
            "degraded": self.degraded,
            "mode": self.mode,
            "dense_weight": round(self.dense_weight, 4),
            "sparse_weight": round(self.sparse_weight, 4),
            "fusion": self.fusion,
            "rrf_k": self.rrf_k,
            "sparse_reserved": self.sparse_reserved,
            "graph_count": self.graph_count,
            "literature_count": self.literature_count,
        }


@dataclass(frozen=True)
class RetrievalResult:
    """检索产出：命中的块 + 过程记录。"""

    chunks: tuple[RetrievedChunk, ...] = ()
    trace: RetrievalTrace = field(default_factory=RetrievalTrace)

    def __bool__(self) -> bool:
        return bool(self.chunks)

    def __len__(self) -> int:
        return len(self.chunks)

    def evidences(self) -> list[Evidence]:
        return [chunk.to_evidence() for chunk in self.chunks]


@dataclass(frozen=True)
class Citation:
    """回答里 [n] 这个编号指向哪条依据。"""

    index: int  # 与上下文里的编号一致，从 1 开始
    title: str
    source: str
    kind: str
    page: int = 0
    score: float = 0.0
    chunk_id: str = ""
    verified: bool = False

    @classmethod
    def from_evidence(cls, index: int, evidence: Evidence) -> "Citation":
        return cls(
            index=index,
            title=evidence.title,
            source=evidence.source,
            kind=evidence.kind.value,
            page=evidence.page,
            score=evidence.score,
            chunk_id=evidence.chunk_id,
            verified=evidence.verified,
        )

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "title": self.title,
            "source": self.source,
            "kind": self.kind,
            "page": self.page,
            "score": round(self.score, 4),
            "chunk_id": self.chunk_id,
            "verified": self.verified,
        }
