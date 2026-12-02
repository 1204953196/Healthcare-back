"""PDF 切片。

把 docs/ 下的医学文献切成能检索的小段，每段记住「来自哪篇、第几页」，
这样回答里才能标注出处（需求 14.8 要求来源可追溯）。

切片策略刻意简单：按字符滑窗，尽量在句号/问号处断开。
医学论文里长表格多，切太碎会丢掉上下文，切太大检索会不准，400 字是个折中。
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

CHUNK_SIZE = 400
CHUNK_OVERLAP = 80
MIN_CHUNK_SIZE = 60  # 太短的碎片（页眉、页码）直接丢掉
# 管理端上传/删除文献都会重建索引，未改动的 PDF 没必要反复解析。
# 键里带内容哈希和切片参数，文件一变自然失效；上限防止长期运行无限占内存。
MAX_CACHED_PDFS = 64
_PARSED_CACHE: OrderedDict[tuple, tuple[TextChunk, ...]] = OrderedDict()
_CACHE_LOCK = threading.Lock()


def clear_chunk_cache() -> None:
    with _CACHE_LOCK:
        _PARSED_CACHE.clear()

# 断句位置优先级：句末标点 > 分号逗号 > 任意位置
SENTENCE_ENDINGS = "。！？；"


@dataclass(frozen=True)
class TextChunk:
    """一段可检索的文本，带来源定位。

    doc_id 和 seq 是接 RAG 之后补的，用来生成稳定块标识（doc:seq）。
    没有它，向量库的 id 是自增的——重建一次索引，所有 id 全变，
    历史引用、评测集、增量更新就都对不上了。
    """

    text: str
    source: str  # 文献标题（文件名去掉扩展名）
    page: int  # 在原 PDF 的第几页，从 1 开始
    doc_id: str = ""  # 文档标识，默认与标题一致
    seq: int = 0  # 在全文中的块序号，从 0 开始


def load_chunks(
    pdf_dir: Path,
    *,
    chunk_size: int = CHUNK_SIZE,
    chunk_overlap: int = CHUNK_OVERLAP,
) -> list[TextChunk]:
    """把目录下所有 PDF 切成片段。

    同一篇文献被拷成两份（`xx.pdf` 与 `xx (1).pdf`）时只切一份：
    文件名不同，块标识就不同，两份内容会一起进索引，检索时互相挤占名额，
    引用列表里还会出现两条一模一样的出处。按文件内容哈希去重最稳，
    改名、改后缀都骗不过它。
    """
    pdf_files = sorted(pdf_dir.glob("*.pdf"))
    if not pdf_files:
        logger.warning("目录下没有找到 PDF：%s", pdf_dir)
        return []

    pdf_files, duplicates = split_duplicate_files(pdf_files)
    if duplicates:
        logger.warning(
            "跳过 %s 个内容重复的 PDF（与已收录文献完全相同）：%s",
            len(duplicates),
            "、".join(path.name for path in duplicates),
        )

    chunks: list[TextChunk] = []
    for pdf_path in pdf_files:
        try:
            chunks.extend(
                _load_one_cached(pdf_path, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
            )
        except Exception:
            # 单个文件坏了不该让整批失败
            logger.exception("解析失败，已跳过：%s", pdf_path.name)

    logger.info("共解析 %s 篇文献，切出 %s 个片段", len(pdf_files), len(chunks))
    return chunks


def split_duplicate_files(pdf_files: list[Path]) -> tuple[list[Path], list[Path]]:
    """按内容哈希把文件分成（保留, 重复）两组，保留先出现的那一份。

    读不出来的文件不参与判重——直接保留，让后面的解析步骤去报错，
    这里悄悄丢掉会让「文件坏了」变成「文件不见了」，更难查。
    """
    kept: list[Path] = []
    duplicates: list[Path] = []
    seen: dict[str, Path] = {}

    for path in pdf_files:
        try:
            digest = _file_digest(path)
        except OSError:
            kept.append(path)
            continue

        if digest in seen:
            duplicates.append(path)
            continue
        seen[digest] = path
        kept.append(path)

    return kept, duplicates


def _file_digest(path: Path, block: int = 1 << 20) -> str:
    """文件内容的 sha1。分块读，避免把几十 MB 的 PDF 整个读进内存。"""
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(block), b""):
            digest.update(piece)
    return digest.hexdigest()


def _load_one_cached(pdf_path: Path, *, chunk_size: int, chunk_overlap: int) -> list[TextChunk]:
    digest = _file_digest(pdf_path)
    key = (str(pdf_path), digest, chunk_size, chunk_overlap)
    with _CACHE_LOCK:
        cached = _PARSED_CACHE.get(key)
        if cached is not None:
            _PARSED_CACHE.move_to_end(key)
            return list(cached)

    chunks = _load_one(pdf_path, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    with _CACHE_LOCK:
        _PARSED_CACHE[key] = tuple(chunks)
        _PARSED_CACHE.move_to_end(key)
        while len(_PARSED_CACHE) > MAX_CACHED_PDFS:
            _PARSED_CACHE.popitem(last=False)
    return list(chunks)


def _load_one(pdf_path: Path, *, chunk_size: int, chunk_overlap: int) -> list[TextChunk]:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    source = _clean_source_name(pdf_path.stem)
    doc_id = _doc_id(pdf_path)
    chunks: list[TextChunk] = []

    for page_number, page in enumerate(reader.pages, start=1):
        text = _normalize(page.extract_text() or "")
        if len(text) < MIN_CHUNK_SIZE:
            continue
        for piece in _split(text, chunk_size, chunk_overlap):
            if _is_noise(piece):
                continue
            chunks.append(
                TextChunk(
                    text=piece,
                    source=source,
                    page=page_number,
                    doc_id=doc_id,
                    seq=len(chunks),
                )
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


def _split(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """滑窗切片，尽量在句末断开。"""
    pieces: list[str] = []
    start = 0
    length = len(text)

    while start < length:
        end = min(start + size, length)
        if end < length:
            end = _find_break(text, start, end, size)

        piece = text[start:end].strip()
        if len(piece) >= MIN_CHUNK_SIZE:
            pieces.append(piece)

        if end >= length:
            break
        start = _align_to_sentence(text, max(end - overlap, start + 1), end)

    return pieces


def _align_to_sentence(text: str, candidate: int, limit: int) -> int:
    """把下一段的起点对齐到句首，避免摘录从半句话开始。"""
    for punctuation in SENTENCE_ENDINGS:
        position = text.find(punctuation, candidate, min(candidate + 80, limit))
        if position != -1:
            return position + 1
    return candidate


def _find_break(text: str, start: int, end: int, size: int = CHUNK_SIZE) -> int:
    """在 [start, end] 里往回找一个合适的断点，找不到就用原位置。"""
    window_start = max(start + size // 2, start)
    for punctuation in SENTENCE_ENDINGS:
        position = text.rfind(punctuation, window_start, end)
        if position != -1:
            return position + 1
    return end


def _slug(text: str) -> str:
    """把文件名压成可用作块标识前缀的字符集。

    块标识要进 Milvus 主键和 URL，中文虽然也能存，但排障时复制粘贴很容易出问题，
    所以只保留 ASCII 字母数字，其余折叠成短横线；全中文时退回哈希。
    """
    ascii_part = re.sub(r"[^0-9A-Za-z]+", "-", text).strip("-").lower()
    if ascii_part:
        return ascii_part[:32]
    return "doc" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]


def _doc_id(pdf_path: Path) -> str:
    """文档标识：文件名 slug + 文件名哈希。

    为什么一定要带哈希？因为清洗后的标题会撞车——「xx研究_NormalPdf (1)」
    和「xx研究_NormalPdf」清洗后是同一个标题，若按标题取 doc_id，
    两个文件的 chunk_id 会完全重叠，写进向量库时后一份直接覆盖前一份，
    而且不会报错。实测 26 篇语料里就有这么一对，悄悄丢了 49 个片段。

    用文件名而不是标题做前缀，则只在「改名」时变化，语义上更稳定。
    """
    stem = pdf_path.stem
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:6]
    return f"{_slug(stem)}-{digest}"


def _is_noise(piece: str) -> bool:
    """参考文献条目、目录页码这类片段对问答没有价值，反而会挤占召回。

    判据取保守值：只有当数字与标点占比极高（典型的文献列表）才丢，
    正常的表格型段落不该被误伤。
    """
    if "参考文献" in piece or "References" in piece:
        return True
    if len(piece) < 120:
        return False
    digits = sum(1 for ch in piece if ch.isdigit() or ch in ".,;:[]()")
    return digits / len(piece) > 0.35
