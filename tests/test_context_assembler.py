"""上下文组装测试。

组装阶段决定「模型到底看到什么」：去重、限额、排序、截断、分层标注。
这几件事出错不会报异常，只会让答案悄悄变差，所以必须逐条钉住。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.service.context_assembler import (
    ContextAssembler,
    ContextBudget,
)


def _literature(text: str, *, source: str = "某共识", page: int = 1, score: float = 0.8) -> Evidence:
    return Evidence(
        kind=EvidenceKind.LITERATURE,
        title=f"{source}（第 {page} 页）",
        summary=text,
        source=source,
        page=page,
        score=score,
        verified=False,
    )


def _graph(*names: str) -> EvidenceBundle:
    return EvidenceBundle(items=[Evidence(kind=EvidenceKind.GRAPH, title=name) for name in names])


def test_verified_facts_come_first_and_are_marked():
    """图谱事实排在文献前面，并且带 verified 标记——可信度不能抹平。"""
    context = ContextAssembler().assemble(_graph("咳嗽"), [_literature("限盐有助于降压。", score=0.95)])

    assert [item.verified for item in context.evidence] == [True, False]
    assert context.graph_count == 1
    assert context.literature_count == 1


def test_citations_match_evidence_order():
    """引用编号必须和依据顺序一一对应，否则正文 [2] 会指错东西。"""
    context = ContextAssembler().assemble(_graph("咳嗽", "发热"), [_literature("多饮水。")])

    assert [citation.index for citation in context.citations] == [1, 2, 3]
    assert context.citations[0].title == "咳嗽"
    assert context.citations[2].kind == EvidenceKind.LITERATURE.value


def test_near_duplicate_chunks_are_dropped():
    """相邻切片有重叠，同一段话不该占两次预算。"""
    duplicate = "普通感冒多为自限性，注意休息、多饮水，一般五到七天可缓解。"

    context = ContextAssembler().assemble(
        None,
        [_literature(duplicate, source="共识A"), _literature(duplicate, source="共识A")],
    )

    assert len(context.evidence) == 1
    assert context.dropped == 1


def test_same_document_is_capped():
    """一篇文档最多取两块，避免一页纸霸屏。"""
    chunks = [_literature(f"第{i}段不同内容。", source="同一篇", page=i, score=0.9 - i * 0.01) for i in range(1, 6)]

    context = ContextAssembler(ContextBudget(max_chunks_per_doc=2)).assemble(None, chunks)

    assert context.literature_count == 2


def test_char_budget_drops_lowest_scoring_first():
    """预算不够时先丢低分块，高分块必须留下。"""
    chunks = [
        _literature("高" * 300 + "。", source="高分", score=0.95),
        _literature("低" * 300 + "。", source="低分", score=0.60),
    ]

    context = ContextAssembler(ContextBudget(char_budget=400, chunk_chars=600)).assemble(None, chunks)

    assert context.literature_count == 1
    assert context.evidence[0].source == "高分"


def test_long_chunk_is_trimmed_at_sentence_end():
    """超长片段按句号截断，不能把半句话塞进上下文。"""
    text = "第一句话结束了。" + "第二句话也很长。" * 60

    context = ContextAssembler(ContextBudget(chunk_chars=60)).assemble(None, [_literature(text)])

    body = context.evidence[0].summary
    assert len(body) <= 60
    assert body.endswith("。")


def test_chunk_without_sentence_break_is_hard_cut():
    """整段没有句号时只能硬截，但长度也不能超预算。"""
    text = "很长的一段没有标点的文字" * 30

    context = ContextAssembler(ContextBudget(chunk_chars=40)).assemble(None, [_literature(text)])

    body = context.evidence[0].summary
    assert len(body) <= 40
    assert body.endswith("…")


def test_empty_inputs_produce_empty_context():
    context = ContextAssembler().assemble(None, [])

    assert not context
    assert context.citations == ()


def test_context_text_includes_title_for_grounding():
    """接地校验拿这段文本做比对，标题里的实体名不能被漏掉。"""
    context = ContextAssembler().assemble(_graph("咳嗽"), [])

    assert "咳嗽" in context.evidence_text()
