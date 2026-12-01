"""PDF 切片。

把 docs/ 下的医学文献切成能检索的小段，每段记住「来自哪篇、第几页」，
这样回答里才能标注出处（需求 14.8 要求来源可追溯）。

切片策略刻意简单：按字符滑窗，尽量在句号/问号处断开。
医学论文里长表格多，切太碎会丢掉上下文，切太大检索会不准，400 字是个折中。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

CHUNK_SIZE = 400
CHUNK_OVERLAP = 80
MIN_CHUNK_SIZE = 60  # 太短的碎片（页眉、页码）直接丢掉

# 断句位置优先级：句末标点 > 分号逗号 > 任意位置
SENTENCE_ENDINGS = "。！？；"


@dataclass(frozen=True)
class TextChunk:
    """一段可检索的文本，带来源定位。"""

    text: str
    source: str  # 文献标题（文件名去掉扩展名）
    page: int  # 在原 PDF 的第几页，从 1 开始


def load_chunks(pdf_dir: Path) -> list[TextChunk]:
    """把目录下所有 PDF 切成片段。"""
    pdf_files = sorted(pdf_dir.glob("*.pdf"))
    if not pdf_files:
        logger.warning("目录下没有找到 PDF：%s", pdf_dir)
        return []

    chunks: list[TextChunk] = []
    for pdf_path in pdf_files:
        try:
            chunks.extend(_load_one(pdf_path))
        except Exception:
            # 单个文件坏了不该让整批失败
            logger.exception("解析失败，已跳过：%s", pdf_path.name)

    logger.info("共解析 %s 篇文献，切出 %s 个片段", len(pdf_files), len(chunks))
    return chunks


def _load_one(pdf_path: Path) -> list[TextChunk]:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    source = _clean_source_name(pdf_path.stem)
    chunks: list[TextChunk] = []

    for page_number, page in enumerate(reader.pages, start=1):
        text = _normalize(page.extract_text() or "")
        if len(text) < MIN_CHUNK_SIZE:
            continue
        chunks.extend(
            TextChunk(text=piece, source=source, page=page_number)
            for piece in _split(text)
        )

    return chunks


def _clean_source_name(stem: str) -> str:
    """去掉下载器加的后缀，回答里引用的书名要干净。

    「某某研究_NormalPdf (1)」→「某某研究」
    """
    name = re.sub(r"[_\s]*\(?\d*\)?\s*$", "", stem)
    name = re.sub(r"[_\s]*[Nn]ormal[Pp]df$", "", name)
    return name.strip() or stem


def _normalize(text: str) -> str:
    """压缩空白、去掉 PDF 抽取的噪声。

    中文论文里几乎每个词后面都跟着一个换行或空格（排版换行），
    直接送进向量模型会把「高血压患者」切成「高血压 患者」，检索和展示都变差。
    """
    text = text.replace("\u3000", " ")
    text = text.replace("\ufffd", "")  # 字体编码损坏留下的替换符
    text = re.sub(r"[ \t]+", " ", text)
    # 汉字之间的空白是排版噪声，直接去掉
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def _split(text: str) -> list[str]:
    """滑窗切片，尽量在句末断开。"""
    pieces: list[str] = []
    start = 0
    length = len(text)

    while start < length:
        end = min(start + CHUNK_SIZE, length)
        if end < length:
            end = _find_break(text, start, end)

        piece = text[start:end].strip()
        if len(piece) >= MIN_CHUNK_SIZE:
            pieces.append(piece)

        if end >= length:
            break
        start = _align_to_sentence(text, max(end - CHUNK_OVERLAP, start + 1), end)

    return pieces


def _align_to_sentence(text: str, candidate: int, limit: int) -> int:
    """把下一段的起点对齐到句首，避免摘录从半句话开始。"""
    for punctuation in SENTENCE_ENDINGS:
        position = text.find(punctuation, candidate, min(candidate + 80, limit))
        if position != -1:
            return position + 1
    return candidate


def _find_break(text: str, start: int, end: int) -> int:
    """在 [start, end] 里往回找一个合适的断点，找不到就用原位置。"""
    window_start = max(start + CHUNK_SIZE // 2, start)
    for punctuation in SENTENCE_ENDINGS:
        position = text.rfind(punctuation, window_start, end)
        if position != -1:
            return position + 1
    return end
