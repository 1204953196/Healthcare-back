"""领域服务：把检索结果组装成「能塞进提示词的上下文」。

这是 RAG 里最容易被跳过、却最影响答案质量的一步。不做组装会出三种事：

1. **上下文超长。** 检索回来的五段文献加起来三千字，加上系统提示词就顶到
   模型的软上限，模型开始丢中间内容（lost in the middle）。
2. **同一段话重复。** 一篇 PDF 的相邻块相似度都高，top_k=4 可能全是同一页的
   四段连续文字，信息密度极低，还挤掉了别处更贴题的证据。
3. **可信度被抹平。** 图谱事实是结构化核验过的，文献摘录没有。混在同一个
   编号列表里，模型会当成一回事，输出时就敢把文献说成定论。

所以组装阶段做四件事：**去重 → 限额 → 排序 → 编号**，并且把「是否已核验」
写进每条依据，让下游的提示词和可靠性判定都能用上。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle
from app.contexts.consultation.domain.model.retrieval import Citation

# 单条依据最多进上下文多少字。医学段落动辄上千字，整段塞进去只会挤掉别的证据；
# 600 字足够覆盖一个完整论述（结论 + 依据 + 例外）。
DEFAULT_CHUNK_CHARS = 600

# 图谱事实不占大篇幅（title 是实体名、summary 是关系名），给一个宽松上限即可，
# 但不能无限——一个科室挂六百多个疾病时，全塞进去反而淹掉文献证据。
DEFAULT_MAX_GRAPH_ITEMS = 30


@dataclass(frozen=True)
class AssembledContext:
    """一次组装的结果。evidence 的顺序 == citations 的编号顺序。"""

    evidence: tuple[Evidence, ...] = ()
    citations: tuple[Citation, ...] = ()
    chars: int = 0
    truncated: bool = False
    graph_count: int = 0
    literature_count: int = 0
    dropped: int = 0  # 因预算/去重被丢掉的块数，用于评测与调参

    def __bool__(self) -> bool:
        return bool(self.evidence)

    @property
    def has_literature(self) -> bool:
        return self.literature_count > 0

    @property
    def has_graph(self) -> bool:
        return self.graph_count > 0

    @property
    def unverified_count(self) -> int:
        return sum(1 for item in self.evidence if not item.verified)

    def to_bundle(self) -> EvidenceBundle:
        return EvidenceBundle(items=list(self.evidence))

    def evidence_text(self) -> str:
        """把上下文拼成纯文本，供接地校验比对用。"""
        return "\n".join(f"{item.title} {item.summary}" for item in self.evidence)


@dataclass(frozen=True)
class ContextBudget:
    """上下文预算。参数化是为了能在评测里扫一组值，而不是改代码。"""

    char_budget: int = 2400
    chunk_chars: int = DEFAULT_CHUNK_CHARS
    max_graph_items: int = DEFAULT_MAX_GRAPH_ITEMS
    max_chunks_per_doc: int = 2
    max_literature_items: int = 6
    min_literature_score: float = 0.0


class ContextAssembler:
    """把「图谱事实」和「文献块」合成一份带编号的上下文。"""

    def __init__(self, budget: ContextBudget | None = None) -> None:
        self._budget = budget or ContextBudget()

    def assemble(
        self,
        graph: EvidenceBundle | None = None,
        chunks: tuple[Evidence, ...] | list[Evidence] = (),
    ) -> AssembledContext:
        budget = self._budget
        selected: list[Evidence] = []
        seen: set[str] = set()
        used = 0
        dropped = 0

        # ---- 1. 图谱事实优先：它已核验、篇幅小、且是用户问题的主语
        graph_items = list(graph.items) if graph else []
        if len(graph_items) > budget.max_graph_items:
            dropped += len(graph_items) - budget.max_graph_items
            graph_items = graph_items[: budget.max_graph_items]

        for item in graph_items:
            key = _fingerprint(item.title, item.summary)
            if key in seen:
                dropped += 1
                continue
            seen.add(key)
            cost = len(item.to_display())
            if used + cost > budget.char_budget:
                dropped += 1
                continue
            selected.append(_as_verified(item))
            used += cost

        graph_count = len(selected)

        # ---- 2. 文献按分数降序：分高的先占预算，分低的自然被截掉
        ranked = sorted(
            (item for item in chunks if item.score >= budget.min_literature_score),
            key=lambda item: item.score,
            reverse=True,
        )

        per_doc: dict[str, int] = {}
        literature_count = 0
        for item in ranked:
            if literature_count >= budget.max_literature_items:
                dropped += 1
                continue

            key = _fingerprint(item.title, item.summary)
            if key in seen:
                dropped += 1
                continue

            doc_key = item.source or item.title
            if per_doc.get(doc_key, 0) >= budget.max_chunks_per_doc:
                dropped += 1
                continue

            trimmed = _trim(item, budget.chunk_chars)
            cost = len(trimmed.to_display())
            if used + cost > budget.char_budget:
                dropped += 1
                continue

            seen.add(key)
            per_doc[doc_key] = per_doc.get(doc_key, 0) + 1
            selected.append(trimmed)
            used += cost
            literature_count += 1

        citations = tuple(
            Citation.from_evidence(index, item) for index, item in enumerate(selected, start=1)
        )
        return AssembledContext(
            evidence=tuple(selected),
            citations=citations,
            chars=used,
            truncated=dropped > 0,
            graph_count=graph_count,
            literature_count=literature_count,
            dropped=dropped,
        )


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #
def _as_verified(item: Evidence) -> Evidence:
    """图谱依据一律标记为已核验，并补上来源（老代码里有些地方没填）。"""
    if item.verified and item.source:
        return item
    return Evidence(
        kind=item.kind,
        title=item.title,
        summary=item.summary,
        source=item.source or "知识图谱",
        chunk_id=item.chunk_id,
        page=item.page,
        score=item.score,
        verified=True,
    )


def _trim(item: Evidence, limit: int) -> Evidence:
    """超长片段按句末截断，绝不从句中砍——半句话进上下文比不给更糟。"""
    text = (item.summary or "").strip()
    if len(text) <= limit:
        return item

    cut = text[:limit]
    for punctuation in ("。", "！", "？", "；", "\n"):
        position = cut.rfind(punctuation)
        if position >= limit // 2:
            cut = cut[: position + 1]
            break
    else:
        # 找不到合适断点才硬截，并且留出省略号的位置，别让长度悄悄超预算
        cut = cut[: max(limit - 1, 0)].rstrip() + "…"

    return Evidence(
        kind=item.kind,
        title=item.title,
        summary=cut,
        source=item.source,
        chunk_id=item.chunk_id,
        page=item.page,
        score=item.score,
        verified=item.verified,
    )


def _fingerprint(title: str, summary: str) -> str:
    """去重指纹：标题 + 正文前 120 字的规范化摘要。

    为什么不整段哈希？相邻切片有 80 字重叠，整段不同、内容其实重复；
    取前 120 字既能抓住重复，又不会把「同一主题不同论述」误杀。
    """
    normalized = re.sub(r"[\s，。；：、,.;:!?！？（）()\[\]【】\"'“”‘’]", "", summary or "")
    basis = f"{title}|{normalized[:120]}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()
