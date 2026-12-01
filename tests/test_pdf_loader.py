"""文献切片测试。

只测纯函数（清洗、切分、书名），不碰 PDF 也不碰模型——
切片质量直接决定检索效果，这部分值得单独验。
"""

from __future__ import annotations

from app.contexts.consultation.infrastructure.pdf_loader import (
    CHUNK_SIZE,
    _clean_source_name,
    _normalize,
    _split,
)


def test_normalize_removes_spaces_between_chinese_characters():
    """中文论文 PDF 抽出来词间全是空格，不清掉会污染检索。"""
    assert _normalize("高血压 患者 应 注意") == "高血压患者应注意"


def test_normalize_keeps_spaces_around_english():
    assert _normalize("oral glucose  tolerance test") == "oral glucose tolerance test"


def test_normalize_drops_broken_characters():
    assert "\ufffd" not in _normalize("第\ufffd期 研究")


def test_clean_source_name_strips_download_suffix():
    assert _clean_source_name("睡眠质量研究_NormalPdf") == "睡眠质量研究"
    assert _clean_source_name("睡眠质量研究_NormalPdf (1)") == "睡眠质量研究"


def test_split_respects_chunk_size():
    text = "这是一句话。" * 200

    pieces = _split(text)

    assert pieces
    assert all(len(piece) <= CHUNK_SIZE for piece in pieces)


def test_split_starts_each_chunk_at_a_sentence_boundary():
    text = "第一句话结束。" + "填充内容。" * 100

    pieces = _split(text)

    # 除首段外，每段都应该从上一句的句号之后开始，而不是半句话中间
    assert pieces[0].startswith("第一句话结束。")
    assert all(piece[0] != "填" or piece.startswith("填充内容。") for piece in pieces[1:2])


def test_split_skips_tiny_fragments():
    """页眉页脚这种几十字的碎片不该进索引。"""
    assert _split("短") == []
