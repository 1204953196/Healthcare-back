"""PDF 切片。

把 docs/ 下的医学文献切成能检索的小段，每段记住「来自哪篇、第几页」，
这样回答里才能标注出处（需求 14.8 要求来源可追溯）。

版面清洗（双栏重排、页眉页脚、参考文献、OCR 回退）全部委托给
``pdf_cleaner.py``；本模块只负责按页调用清洗规则、切片、缓存与文档标识。
规则口径见 ``docs/文献切片清洗规则.md``。

切片策略刻意简单：按字符滑窗，尽量在句号/问号处断开。
医学论文里长表格多，切太碎会丢掉上下文，切太大检索会不准，400 字是个折中。

文本抽取用 PyMuPDF：它自带 Adobe-GB1 等 CMap，能正确还原 pypdf 抽成
「ᇏ〆၄॓」这类乱码的中文。少数老 PDF 连 glyph 映射都没有，此时回退 OCR。
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from datetime import datetime
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from app.contexts.consultation.infrastructure.pdf_cleaner import (
    CLEANING_VERSION,
    CleaningReport,
    PageBlocks,
    extract_blocks,
    filter_headers_footers,
    ocr_blocks,
    order_blocks,
    trim_leading_front_matter,
    trim_references,
)

logger = logging.getLogger(__name__)

CHUNK_SIZE = 400
CHUNK_OVERLAP = 80
MIN_CHUNK_SIZE = 60  # 太短的碎片（页眉、页码）直接丢掉
# 管理端上传/删除文献都会重建索引，未改动的 PDF 没必要反复解析。
# 键里带内容哈希和切片参数，文件一变自然失效；上限防止长期运行无限占内存。
MAX_CACHED_PDFS = 64
_PARSED_CACHE: OrderedDict[tuple, tuple[TextChunk, ...]] = OrderedDict()
_CACHE_LOCK = threading.Lock()

# OCR 引擎很重，且只在没有可用字符映射的老 PDF 上才需要，按需创建一次。
_OCR_ENGINE = None
_OCR_LOCK = threading.Lock()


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
    # 缓存键带清洗规则版本：规则升级后不能继续复用旧切片
    key = (str(pdf_path), digest, chunk_size, chunk_overlap, CLEANING_VERSION)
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


def _char_ratios(text: str) -> tuple[float, float, float]:
    """返回（汉字、字母数字、其他符号）在可见字符中的占比。"""
    visible = [ch for ch in text if not ch.isspace()]
    if not visible:
        return 0.0, 0.0, 0.0
    cjk = sum(1 for ch in visible if "\u4e00" <= ch <= "\u9fff")
    alnum = sum(1 for ch in visible if ch.isalnum() and not ("\u4e00" <= ch <= "\u9fff"))
    symbol = len(visible) - cjk - alnum
    return cjk / len(visible), alnum / len(visible), symbol / len(visible)


def _text_quality(text: str) -> float:
    """给抽取结果打分：正常文本字母/汉字多，乱码文本符号占比异常高。"""
    cjk, alnum, symbol = _char_ratios(text)
    return cjk * 2 + alnum - symbol


def _looks_garbled(text: str) -> bool:
    """识别「!"#$%&’()*」这类没有字符映射的 PDF 抽取结果。"""
    if len(text) < 80:
        return False
    cjk, _alnum, symbol = _char_ratios(text)
    return cjk < 0.02 and symbol > 0.35


def _get_ocr_engine():
    global _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR()
        return _OCR_ENGINE


def _ocr_page(page: pymupdf.Page) -> str:
    """对没有字符映射的页面渲染成图片后 OCR（按阅读位置拼回文本）。"""
    blocks = ocr_blocks(page, _get_ocr_engine())
    blocks.sort(key=lambda block: (round(block.y0, 1), block.x0))
    return "\n".join(block.text for block in blocks)


def _page_text(page: pymupdf.Page) -> str:
    text = page.get_text("text") or ""
    if not _looks_garbled(text):
        return text
    try:
        ocr_text = _ocr_page(page)
    except Exception:
        logger.warning("OCR 回退失败，页面文本可能仍有乱码", exc_info=True)
        return text
    return ocr_text if _text_quality(ocr_text) > _text_quality(text) else text


def _page_layout(page: pymupdf.Page, page_number: int) -> tuple[PageBlocks, bool]:
    """抽取一页的块并排成阅读顺序；返回（页面块, 是否走了 OCR）。"""
    blocks = extract_blocks(page)
    native_text = "\n".join(block.text for block in blocks)
    used_ocr = False
    if _looks_garbled(native_text):
        try:
            blocks = ocr_blocks(page, _get_ocr_engine())
            used_ocr = True
        except Exception:
            logger.warning("OCR 回退失败，本页按原始抽取结果处理", exc_info=True)

    page_width = float(page.rect.width)
    layout, ordered = order_blocks(blocks, page_width)
    if layout != "double":
        # 双栏页即使页内有表也按双栏走（整页行优先会把左右栏正文交叉）；
        # 只有单栏页才需要判断「整页是不是表格」。
        try:
            has_table = bool(page.find_tables().tables)
        except Exception:
            has_table = False
        if has_table:
            layout, ordered = order_blocks(blocks, page_width, has_table=True)
    return (
        PageBlocks(
            number=page_number,
            width=page_width,
            height=float(page.rect.height),
            layout=layout,
            blocks=ordered,
        ),
        used_ocr,
    )


def _load_one(pdf_path: Path, *, chunk_size: int, chunk_overlap: int) -> list[TextChunk]:
    source = _clean_source_name(pdf_path.stem)
    doc_id = _doc_id(pdf_path)
    chunks: list[TextChunk] = []

    with pymupdf.open(str(pdf_path)) as document:
        pages: list[PageBlocks] = []
        ocr_pages = 0
        for page_number, page in enumerate(document, start=1):
            page_blocks, used_ocr = _page_layout(page, page_number)
            pages.append(page_blocks)
            ocr_pages += 1 if used_ocr else 0

        report = CleaningReport(
            pages=len(pages),
            ocr_pages=ocr_pages,
            double_column_pages=sum(1 for page in pages if page.layout == "double"),
            table_pages=sum(1 for page in pages if page.layout == "table"),
        )
        # 顺序很重要：先按边缘带/内容特征去掉页眉页脚，再做参考文献截断，
        # 否则页码、卷期会混进「文末条目段」的统计里。
        report.header_footer_blocks = filter_headers_footers(pages)
        report.front_matter_blocks = trim_leading_front_matter(pages)
        trimmed = trim_references(pages)
        if trimmed is not None:
            report.reference_page, report.reference_blocks, keep = trimmed
            report.kept_appendix = bool(keep)

        for page in pages:
            text = _normalize("\n".join(block.text for block in page.blocks))
            if len(text) < MIN_CHUNK_SIZE:
                continue
            for piece in _split(text, chunk_size, chunk_overlap):
                if _is_noise(piece):
                    continue
                chunks.append(
                    TextChunk(
                        text=piece,
                        source=source,
                        page=page.number,
                        doc_id=doc_id,
                        seq=len(chunks),
                    )
                )

        report.log(logger, source)

    return chunks


def clean_source_name(stem: str) -> str:
    """对外暴露的文献名清洗规则，管理端列表用它和向量库标题对齐。"""
    return _clean_source_name(stem)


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
    text = "".join(
        ch for ch in text
        if ch in "\n\r\t" or ord(ch) >= 32 or ch == "\u3000"
    )
    text = text.replace("\u3000", " ")
    text = text.replace("\ufffd", "")  # 字体编码损坏留下的替换符
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[ \t]+", " ", text)
    # 汉字之间的空白是排版噪声，直接去掉
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def doc_id_for(pdf_path: Path) -> str:
    """对外暴露的文档标识，与向量库 doc_id 保持同一算法。"""
    return _doc_id(pdf_path)


def content_hash_for(pdf_path: Path) -> str:
    """文件正文 SHA256，分块读避免大文件占满内存。"""
    digest = hashlib.sha256()
    with pdf_path.open("rb") as handle:
        for piece in iter(lambda: handle.read(1 << 20), b""):
            digest.update(piece)
    return digest.hexdigest()


_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _clean_meta_value(value) -> str:
    text = str(value or "")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = text.replace("\ufffd", "").replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", text).strip()


def _has_control_chars(value) -> bool:
    return any(ord(ch) < 32 and ch not in "\n\r\t" for ch in str(value or ""))


def _is_trustworthy_title(raw: str, value: str) -> bool:
    """过滤 PDF 元数据里的 UUID、控制字符和「!!!!!!」这类无效标题。"""
    if not value or len(value) < 4 or _UUID_PATTERN.fullmatch(value):
        return False
    if _has_control_chars(raw):
        return False
    cjk, alnum, symbol = _char_ratios(value)
    return cjk + alnum >= 0.6 and symbol < 0.3


def _is_trustworthy_author(raw: str, value: str) -> bool:
    if not value or len(value) < 2 or _has_control_chars(raw):
        return False
    cjk, alnum, _symbol = _char_ratios(value)
    return cjk + alnum >= 0.6


def extract_metadata(pdf_path: Path) -> dict:
    """从 PDF 元数据与首页文本推断文献元数据。

    元数据字段经常是出版商塞进去的乱码（UUID、`\\x01 jiamr`、`!!!!!!`），
    所以先做可信度检查，不可信时退回清洗后的文件名——文件名至少是用户能看懂的。
    """
    result = {"title": "", "authors": "", "publish_year": 0, "abstract": "", "doi": ""}
    try:
        with pymupdf.open(str(pdf_path)) as document:
            info = document.metadata or {}
            head_parts: list[str] = []
            for index, page in enumerate(document):
                if index >= 2:
                    break
                head_parts.append(_normalize(_page_text(page)))
            head = "\n".join(part for part in head_parts if part)
    except Exception:
        logger.exception("提取文献元数据失败，按空值处理：%s", pdf_path.name)
        return result

    raw_title = str(info.get("title") or "")
    raw_authors = str(info.get("author") or "")
    title = _clean_meta_value(raw_title)
    authors = _clean_meta_value(raw_authors)
    if not _is_trustworthy_title(raw_title, title):
        title = clean_source_name(pdf_path.stem)
    if not _is_trustworthy_author(raw_authors, authors):
        authors = ""
        match = re.search(r"(?:作\s*者|Author[s]?)\s*[:：]\s*([^\n]{2,200})", head, re.I)
        if match and _is_trustworthy_author("", match.group(1).strip()):
            authors = match.group(1).strip()

    year = 0
    year_match = re.search(r"(?:19|20)\d{2}", str(info.get("creationDate") or ""))
    if year_match:
        year = int(year_match.group())
    if not (1900 <= year <= datetime.now().year + 1):
        current_year = datetime.now().year
        years = [
            int(value)
            for value in re.findall(r"\b(?:19\d{2}|20[0-2]\d)\b", head)
            if 1900 <= int(value) <= current_year + 1
        ]
        year = years[0] if years else 0

    abstract = ""
    match = re.search(
        r"(?:摘\s*要|Abstract)\s*[:：]?\s*(.+?)(?=关键词|Key\s*words|中图分类|DOI|引文|$)",
        head,
        re.I | re.S,
    )
    if match:
        abstract = _normalize(match.group(1)).strip()[:2000]

    doi = ""
    match = re.search(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b", head)
    if match:
        doi = match.group(1)

    result.update(
        title=title[:512],
        authors=authors[:1024],
        publish_year=year,
        abstract=abstract,
        doi=doi[:128],
    )
    return result


def _guess_title(head: str, fallback: str) -> str:
    """标题兜底：取首页汉字最多的一行，否则退回文件名。"""
    best = fallback
    best_score = -1.0
    for line in head.splitlines():
        line = line.strip()
        if not (6 <= len(line) <= 120) or line.isdigit():
            continue
        cjk, alnum, _symbol = _char_ratios(line)
        score = cjk * 3 + alnum * 0.5
        if score > best_score:
            best_score = score
            best = line
    return best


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

    参考文献已在版面清洗阶段按小节整体截断；这里只兜底过滤「整块都是条目」
    的高数字/标点密度片段。判据取保守值，正常的表格型段落不该被误伤。
    """
    if len(piece) < 120:
        return False
    digits = sum(1 for ch in piece if ch.isdigit() or ch in ".,;:[]()")
    return digits / len(piece) > 0.35
