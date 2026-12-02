"""文献切片测试。

只测纯函数（清洗、切分、书名），不碰 PDF 也不碰模型——
切片质量直接决定检索效果，这部分值得单独验。
"""

from __future__ import annotations

from app.contexts.consultation.infrastructure.pdf_loader import (
    CHUNK_SIZE,
    _clean_source_name,
    _doc_id,
    _normalize,
    _split,
    split_duplicate_files,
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


def test_doc_id_distinguishes_files_sharing_a_title(tmp_path):
    """回归：同名文献（下载器加了 (1) 后缀）不能拿到同一个 doc_id。

    标题清洗会把「研究_NormalPdf (1)」折成「研究」，两个文件的块标识于是完全重叠，
    写进向量库时后一份直接覆盖前一份——不报错，但片段静默丢失。
    实测语料里就有这么一对，丢了 49 个片段。
    """
    first = tmp_path / "研究_NormalPdf.pdf"
    second = tmp_path / "研究_NormalPdf (1).pdf"

    assert _clean_source_name(first.stem) == _clean_source_name(second.stem)
    assert _doc_id(first) != _doc_id(second)


def test_split_duplicate_files_keeps_one_copy_of_the_same_content(tmp_path):
    """同一篇文献被拷成两份时只切一份。

    文件名不同 → doc_id 不同 → 两份一模一样的片段同时进索引，
    检索时互相挤占 top_k，引用列表里还会出现两条相同出处。
    实测语料里 `xx.pdf` 与 `xx (1).pdf` 就是同一份文件（61 个重复片段）。
    """
    original = tmp_path / "文献.pdf"
    copy = tmp_path / "文献 (1).pdf"
    other = tmp_path / "另一篇.pdf"
    original.write_bytes(b"%PDF-1.4 same bytes")
    copy.write_bytes(b"%PDF-1.4 same bytes")
    other.write_bytes(b"%PDF-1.4 different bytes")

    kept, duplicates = split_duplicate_files([original, copy, other])

    assert kept == [original, other]
    assert duplicates == [copy]


def test_split_duplicate_files_keeps_unreadable_files(tmp_path):
    """读不出来的文件要留给解析步骤去报错，这里悄悄丢掉会让故障更难查。"""
    missing = tmp_path / "不存在.pdf"

    kept, duplicates = split_duplicate_files([missing])

    assert kept == [missing]
    assert duplicates == []

