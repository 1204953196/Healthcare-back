"""PDF 版面清洗规则（页眉/页脚、双栏阅读顺序、参考文献截断）。

为什么单独一层：PyMuPDF 的 ``page.get_text("text")`` 按内容流顺序吐字，
双栏论文一旦遇到跨栏标题、表格或图注，左右栏就会串行；页眉页脚（期刊名、
卷期、页码、DOI、收稿日期、作者简介）也会混进每一页的第一段。这些东西对
问答没有价值，却会稳定地占据向量库的召回名额。

本模块只做「块级」判断，不负责切片：

1. **版面识别**：按块的横向位置判断单栏 / 双栏 / 表格页。双栏页以跨栏块
   （标题、表题、通栏图注）为分界，逐段先左栏后右栏排序；表格页按行优先
   排序，避免把表格按左右两栏拆散。
2. **页眉页脚**：只处理页面上下边缘带内的块，并且要同时满足「位置在边缘」
   与「像页眉页脚」——页码、卷期、期刊名、DOI/URL、收稿日期、基金项目、
   作者简介、版权声明，或同一行在至少 2~3 页的相同位置重复出现。正文段落
   即使落在边缘带，只要不命中这些特征就不会被删。
3. **参考文献**：优先找「参考文献 / References / Bibliography」标题，标题
   必须像独立小节（不在表格行里、不贴着右边界），且后面确实跟着条目；找不到
   标题时退化为「文末连续的条目段」检测。截断后如果还有「附录 / Appendix」
   小节，则保留附录。
4. **OCR 页**：没有字符映射的扫描件先走 OCR，OCR 结果同样带坐标，因此沿用
   完全相同的页眉页脚/参考文献规则，不另写一套。

规则版本写进 ``CLEANING_VERSION``，并参与切片缓存键与索引清单版本指纹：
规则一改，旧缓存与旧清单自动失效，不会出现「代码换了、库里还是旧切片」。
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

import pymupdf

# 规则版本：改变任何清洗行为都要 +1，并同步让索引清单版本变化
CLEANING_VERSION = "layout-clean-v1"

# 页面上下边缘带：页眉块整体落在 10.5% 高度以内，页脚块从 92% 高度开始。
# 取值来自语料实测（正文首行最低约 10.6%，末行最高约 91.8%）。
TOP_BAND_RATIO = 0.105
BOTTOM_BAND_RATIO = 0.92

# 双栏判定的最小块数：左右两栏各至少 2 块，窄块占全页至少 40%
MIN_COLUMN_BLOCKS = 2
COLUMN_WIDTH_RATIO = 0.58
FULL_WIDTH_RATIO = 0.55

# 页脚小字（收稿日期、作者简介等）不会出现在正文中部，按内容特征识别
_PAGE_NUMBER_RE = re.compile(r"^[\s\-–—·•·]*\d{1,4}[\s\-–—·•·]*$")
_VOLUME_ISSUE_RE = re.compile(
    r"(第\s*\d+\s*卷|第\s*[0-9A-Za-z○一二三四五六七八九十]{1,3}\s*期|"
    r"vol\.?\s*\d+|no\.?\s*\d+|"
    r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)",
    re.I,
)
_JOURNAL_HINT_RE = re.compile(
    r"(学报|期刊|杂志|journal|acad|univ|acta|chinese|中华|中国|医学|"
    r"press|出版社| editorial)",
    re.I,
)
_FOOTER_HINT_RE = re.compile(
    r"(doi\s*[:：]|https?://|www\.|e-?mail|©|copyright|open\s+access|"
    r"收稿日期|录用日期|修回日期|基金项目|资助项目|作者简介|第一作者|"
    r"通信作者|通讯作者|correspondence|作者贡献|利益冲突|开放获取|"
    r"下转第|上接第|本文编辑|责任编辑)",
    re.I,
)
_FOOTER_START_RE = re.compile(
    r"^(收稿日期|录用日期|修回日期|基金项目|资助项目|作者简介|第一作者|"
    r"通信作者|通讯作者|本文编辑|责任编辑|correspondence)",
    re.I,
)
_FOOTNOTE_CONT_RE = re.compile(r"(e-?mail|@|通信作者|通讯作者|基金|资助|修回)", re.I)
_SECTION_LABEL_RE = re.compile(r"^[·•]\s*.{1,14}\s*[·•]$")
_CONTINUATION_RE = re.compile(r"(上接第|下转第|转第\s*\d+\s*页)")
_METADATA_LINE_RE = re.compile(r"(orcid\.org|https?://orcid)", re.I)

_REFERENCE_HEADING_RE = re.compile(
    r"^(?:参\s*考\s*文\s*献|references?|bibliography|literature\s+cited|"
    r"works\s+cited|cited\s+literature)$",
    re.I,
)
_REFERENCE_MARKER_RE = re.compile(
    r"^(?:\[\s*\d{1,3}\s*\]|［\s*\d{1,3}\s*］|\(\s*\d{1,3}\s*\)|"
    r"\d{1,3}\s*[.、]\s*|\d{1,3}\s+[A-Z][A-Za-z\-]+|"
    r"\d{1,3}\s+[\u4e00-\u9fff])"
)
_CITATION_HINT_RE = re.compile(
    r"(?i)(et\s+al|\bdoi\b|\[J\]|［J］|\bvol\.?\b|\bno\.?\b|\bpp?\.?\s*\d|"
    r"(?:19|20)\d{2})"
)
# 正文段落以「[17]。」「［3］，」开头是行内引用，不是参考文献条目
_INLINE_CITATION_RE = re.compile(r"^[\[［]\s*\d{1,3}\s*[\]］]\s*[。，、；：,.;:]")
_APPENDIX_HEADING_RE = re.compile(
    r"^(?:附\s*录|appendix|supplementary\s+(?:material|information)|"
    r"补充材料)",
    re.I,
)


@dataclass(frozen=True)
class TextBlock:
    """页面上的一个文本块，坐标单位与 PDF 页面一致。"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    font_size: float = 0.0

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass
class PageBlocks:
    """一页的块集合，以及清洗过程中的统计。"""

    number: int
    width: float
    height: float
    layout: str = "single"
    blocks: list[TextBlock] = field(default_factory=list)


def extract_blocks(page: pymupdf.Page) -> list[TextBlock]:
    """抽取页面文本块（保留坐标与字号），图片块跳过。"""
    blocks: list[TextBlock] = []
    try:
        data = page.get_text("dict") or {}
    except Exception:  # 极少数字体损坏页面会让 dict 抽取抛错
        return _extract_blocks_by_lines(page)

    for raw in data.get("blocks", []):
        if raw.get("type") != 0:
            continue
        lines = raw.get("lines") or []
        texts: list[str] = []
        sizes: list[float] = []
        for line in lines:
            spans = line.get("spans") or []
            piece = "".join(str(span.get("text") or "") for span in spans)
            if piece.strip():
                texts.append(piece)
            sizes.extend(float(span.get("size") or 0.0) for span in spans)
        text = "\n".join(texts).strip()
        if not text:
            continue
        x0, y0, x1, y1 = (float(value) for value in raw.get("bbox", (0, 0, 0, 0)))
        blocks.append(
            TextBlock(text=text, x0=x0, y0=y0, x1=x1, y1=y1,
                      font_size=max(sizes) if sizes else 0.0)
        )
    return blocks


def _extract_blocks_by_lines(page: pymupdf.Page) -> list[TextBlock]:
    blocks: list[TextBlock] = []
    for raw in page.get_text("blocks"):
        if raw[6] != 0:
            continue
        text = str(raw[4]).strip()
        if not text:
            continue
        x0, y0, x1, y1 = (float(value) for value in raw[:4])
        blocks.append(TextBlock(text=text, x0=x0, y0=y0, x1=x1, y1=y1))
    return blocks


def ocr_blocks(page: pymupdf.Page, engine) -> list[TextBlock]:
    """把 OCR 结果转成带坐标的块，后续规则与文本型 PDF 完全一致。"""
    import numpy as np

    pixmap = page.get_pixmap(
        matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csRGB, alpha=False
    )
    image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, 3
    )
    result, _elapsed = engine(image)
    blocks: list[TextBlock] = []
    for item in result or []:
        box, text, _score = item
        text = str(text or "").strip()
        if not text or not box:
            continue
        xs = [float(point[0]) / 2 for point in box]
        ys = [float(point[1]) / 2 for point in box]
        blocks.append(
            TextBlock(text=text, x0=min(xs), y0=min(ys), x1=max(xs), y1=max(ys))
        )
    return blocks


def detect_layout(blocks: list[TextBlock], page_width: float) -> str:
    """判断页面是单栏还是双栏。

    表格页由 ``page.find_tables()`` 单独判定（见 ``order_blocks`` 的
    ``has_table`` 参数），不能只靠「短块分几簇」猜：参考文献页的续行、
    页码也会形成多簇，误判成表格会把左右栏按行交叉，读起来反而是乱的。
    """
    if not blocks or page_width <= 0:
        return "single"
    mid = page_width / 2
    narrow = [
        block for block in blocks
        if block.width < page_width * COLUMN_WIDTH_RATIO
    ]
    if len(narrow) < 4:
        return "single"

    left = sum(1 for block in narrow if block.center_x < mid - page_width * 0.02)
    right = sum(1 for block in narrow if block.center_x > mid + page_width * 0.02)
    if left >= MIN_COLUMN_BLOCKS and right >= MIN_COLUMN_BLOCKS:
        if left + right >= max(4, int(len(blocks) * 0.4)):
            return "double"
    return "single"


def order_blocks(
    blocks: list[TextBlock], page_width: float, *, has_table: bool = False
) -> tuple[str, list[TextBlock]]:
    """按阅读顺序排列块；返回（版面, 有序块）。

    表格页按行优先，避免把表格按左右两栏拆散。双栏页以跨栏块为分界：
    两个跨栏块之间的区域先整栏左、再整栏右，这样不会出现「左栏第一行 →
    右栏第一行 → 左栏第二行」的串行。
    """
    if has_table:
        layout = detect_layout(blocks, page_width)
        # 只有「本来就不是双栏」的页面才整页按表格行优先。正文双栏 + 页内
        # 一张表很常见，整页行优先会把左右栏正文按行交叉，代价比表格串行更大。
        if layout != "double":
            return "table", sorted(blocks, key=lambda item: (round(item.y0, 1), item.x0))

    layout = detect_layout(blocks, page_width)
    if layout == "double" and page_width > 0:
        mid = page_width / 2
        full = [
            block for block in blocks
            if block.width >= page_width * FULL_WIDTH_RATIO
            or (
                block.x0 < mid - page_width * 0.12
                and block.x1 > mid + page_width * 0.12
            )
        ]
        columns = [block for block in blocks if block not in full]
        if full:
            ordered: list[TextBlock] = []
            cursor = -math.inf
            for anchor in sorted(full, key=lambda item: (item.y0, item.x0)):
                ordered.extend(
                    _column_order(
                        [b for b in columns if cursor < b.center_y <= anchor.y0], mid
                    )
                )
                ordered.append(anchor)
                cursor = max(cursor, anchor.y1)
            ordered.extend(
                _column_order([b for b in columns if b.center_y > cursor], mid)
            )
            return layout, ordered
        return layout, _column_order(columns, mid)

    # 表格页按行优先；单栏页同样按 y 再 x，跨栏图注不会把正文顺序打乱
    return layout, sorted(blocks, key=lambda item: (round(item.y0, 1), item.x0))


def _column_order(blocks: list[TextBlock], mid: float) -> list[TextBlock]:
    left = sorted(
        [b for b in blocks if b.center_x <= mid], key=lambda item: (item.y0, item.x0)
    )
    right = sorted(
        [b for b in blocks if b.center_x > mid], key=lambda item: (item.y0, item.x0)
    )
    return left + right


def _band_signature(text: str) -> str:
    """把行内数字/标点归一化，便于跨页比较「同一行页眉」。"""
    compact = re.sub(r"\s+", "", text.lower())
    compact = re.sub(r"\d", "#", compact)
    # 刊头同一行在不同页可能用「·」「.」「—」等不同符号，统一去掉
    compact = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9#]+", "", compact)
    return compact[:160]


def running_line_counts(pages: list[PageBlocks]) -> Counter:
    """统计上下边缘带里每行出现在多少页，用于识别重复页眉/页脚。"""
    counts: Counter = Counter()
    for page in pages:
        seen: set[str] = set()
        for block in page.blocks:
            if not _in_margin(block, page):
                continue
            signature = _band_signature(block.text)
            if len(signature) < 2 or signature in seen:
                continue
            seen.add(signature)
            counts[signature] += 1
    return counts


def _in_margin(block: TextBlock, page: PageBlocks) -> bool:
    return (
        block.y1 <= page.height * TOP_BAND_RATIO
        or block.y0 >= page.height * BOTTOM_BAND_RATIO
    )


def is_header_footer(
    block: TextBlock,
    page: PageBlocks,
    running_counts: Counter,
    total_pages: int,
) -> bool:
    """边缘带里的块是否属于页眉/页脚。"""
    if not block.text.strip() or page.height <= 0:
        return False

    raw_text = re.sub(r"\s+", " ", block.text).strip()
    if _CONTINUATION_RE.search(raw_text) or _METADATA_LINE_RE.search(raw_text):
        # 跨页接续标记与 ORCID 作者信息不属于正文，位置不固定
        return True

    in_top = block.y1 <= page.height * TOP_BAND_RATIO
    in_bottom = block.y0 >= page.height * BOTTOM_BAND_RATIO
    # 首页脚注（收稿日期/基金/作者简介）常排在 88%~92% 高度，单靠底部带抓不到；
    # 只在这个区域里认「以脚注字段开头」或「带邮箱/资助等续行特征」的块。
    in_footer_zone = block.y0 >= page.height * 0.78
    if not (in_top or in_bottom or in_footer_zone):
        return False

    text = raw_text
    if _PAGE_NUMBER_RE.match(text):
        return True
    if block.y0 <= page.height * 0.03 and len(text) <= 8:
        # 刊头被拆剩的「, 等」「·」「第3期」碎片；正文首行通常不会紧贴页顶
        return True
    if len(text) <= 8 and not re.search(r"[\u4e00-\u9fffA-Za-z]", text):
        # 印刷色标「CMYK」、孤立标点等
        return True
    if _FOOTER_HINT_RE.search(text) and (in_bottom or in_footer_zone):
        return True
    if in_footer_zone and _FOOTER_START_RE.match(text):
        return True
    if in_footer_zone and block.y0 >= page.height * 0.82 and _FOOTNOTE_CONT_RE.search(text):
        return True
    if in_top and _SECTION_LABEL_RE.match(text):
        return True
    if in_top and block.font_size <= 11 and len(text) <= 90 and _JOURNAL_HINT_RE.search(text):
        # 期刊名/英文刊名单独成行（卷期、日期在另外的块里）
        return True
    if _VOLUME_ISSUE_RE.search(text) and (
        _JOURNAL_HINT_RE.search(text) or len(text) <= 50
    ):
        return True

    threshold = 2 if total_pages <= 4 else 3
    signature = _band_signature(text)
    if len(signature) >= 2 and running_counts.get(signature, 0) >= threshold:
        return True
    return False


def filter_headers_footers(pages: list[PageBlocks]) -> int:
    """就地删除页眉页脚，返回删除块数。"""
    counts = running_line_counts(pages)
    total = len(pages)
    removed = 0
    for page in pages:
        kept = [
            block for block in page.blocks
            if not is_header_footer(block, page, counts, total)
        ]
        removed += len(page.blocks) - len(kept)
        page.blocks = kept
    return removed


def _heading_text(block: TextBlock) -> str:
    text = re.sub(r"\s+", "", block.text).strip()
    # 兼容「【参考文献】」「[References]」「6 参考文献」这类排法
    text = text.strip("【】[]［］()（）:：.。 ")
    text = re.sub(r"^(?:\d{1,2}|[一二三四五六七八九十]{1,3})[.、]?", "", text)
    return text.strip()


def is_reference_heading(block: TextBlock, page: PageBlocks) -> bool:
    text = _heading_text(block)
    if not text or len(text) > 24:
        return False
    if not _REFERENCE_HEADING_RE.match(text):
        return False
    # 表格列头（表 1 的 References 列）会贴着右边界；两栏页正文的右栏也可能
    # 出现同名标题，所以再看同一行是否有多个表格单元格。
    if page.width and block.center_x > page.width * 0.78:
        return False
    if page.layout == "table":
        same_row = [
            other for other in page.blocks
            if other is not block
            and not (other.y1 < block.y0 or other.y0 > block.y1)
            and abs(other.center_x - block.center_x) > page.width * 0.12
        ]
        if len(same_row) >= 2:
            return False
    return True


def _looks_like_reference_entry(block: TextBlock) -> bool:
    text = block.text.strip()
    if len(text) < 12:
        return False
    if not _REFERENCE_MARKER_RE.match(text):
        return False
    if _INLINE_CITATION_RE.match(text):
        return False
    # 方括号编号是 GB/T 7714 / 温哥华格式里最强的条目信号，即使年份被拆到
    # 下一行也先当成条目起点。
    if text.startswith(("[", "［")) and len(text) >= 15:
        return True
    if _CITATION_HINT_RE.search(text):
        return True
    # 很多条目被 PDF 拆成多行：编号所在行只有作者/标题，年份在下一行。
    # 编号 + 较长正文已足够作为「条目起点」，年份缺失交给后续行补证据。
    return len(text) >= 45


def _reference_tail_score(blocks: list[TextBlock]) -> tuple[int, float]:
    starts = sum(1 for block in blocks if _looks_like_reference_entry(block))
    return starts, starts / max(1, len(blocks))


def _find_heading_cut(pages: list[PageBlocks]) -> tuple[int, int] | None:
    total = len(pages)
    for page_index, page in enumerate(pages):
        for block_index, block in enumerate(page.blocks):
            if not is_reference_heading(block, page):
                continue
            text = _heading_text(block)
            trailing = [
                other
                for later in pages[page_index + 1:]
                for other in later.blocks
            ]
            # 双栏参考文献页的左右栏会交替出现条目正文行，只看 6 块容易漏；
            # 放宽到 24 块，但要求至少 2 条真正的条目起点。
            lookahead = page.blocks[block_index + 1:][:24] + trailing[:24]
            starts, _ratio = _reference_tail_score(lookahead)
            chinese = text.startswith("参考文献")
            near_end = page_index >= int(total * 0.5)
            if starts >= 2 or (chinese and near_end and len(lookahead) >= 3):
                return page_index, block_index
    return None


def _find_trailing_cut(pages: list[PageBlocks]) -> tuple[int, int] | None:
    """从文末 50% 开始找「连续条目段」的起点，作为标题缺失/标题偏晚的兜底。

    老论文常把「参考文献」排成正文样式，或标题出现在右栏顶部、左栏末尾
    已经开始排条目；只按标题位置截断会漏掉标题之前的条目。
    """
    total = len(pages)
    start_page = max(0, int(total * 0.5))
    for page_index in range(start_page, total):
        page = pages[page_index]
        for block_index, block in enumerate(page.blocks):
            if not _looks_like_reference_entry(block):
                continue
            tail = page.blocks[block_index:] + [
                other
                for later in pages[page_index + 1:]
                for other in later.blocks
            ]
            starts, ratio = _reference_tail_score(tail)
            if len(tail) >= 8 and starts >= 4 and ratio >= 0.2:
                return page_index, block_index
    return None


def find_reference_cut(pages: list[PageBlocks]) -> tuple[int, int] | None:
    """返回（页下标, 块下标）；找不到返回 None。

    标题位置与「文末连续条目段」都算候选，取更靠前者：标题在右栏顶部时，
    左栏末尾可能已经排了条目；标题缺失时则只能靠条目段。
    """
    heading = _find_heading_cut(pages)
    trailing = _find_trailing_cut(pages)
    if heading is None:
        return trailing
    if trailing is None:
        return heading
    return min(heading, trailing)


def _appendix_cut(pages: list[PageBlocks], cut: tuple[int, int]) -> tuple[int, int] | None:
    """参考文献之后若还有附录，保留附录。"""
    page_index, block_index = cut
    for later_index in range(page_index, len(pages)):
        start = block_index + 1 if later_index == page_index else 0
        for index in range(start, len(pages[later_index].blocks)):
            text = _heading_text(pages[later_index].blocks[index])
            if text and len(text) <= 32 and _APPENDIX_HEADING_RE.match(text):
                return later_index, index
    return None


def _trim_trailing_reference_run(page: PageBlocks) -> int:
    """删掉页面末尾连续的参考文献条目（处理「标题在右栏、左栏末尾还有条目」）。"""
    if not page.blocks:
        return 0
    last = page.blocks[-1]
    if not (_looks_like_reference_entry(last) or _CITATION_HINT_RE.search(last.text)):
        return 0
    for index, block in enumerate(page.blocks):
        if not _looks_like_reference_entry(block):
            continue
        tail = page.blocks[index:]
        starts, ratio = _reference_tail_score(tail)
        if len(tail) >= 4 and starts >= 3 and ratio >= 0.25:
            removed = len(tail)
            page.blocks = page.blocks[:index]
            return removed
    return 0


def trim_references(pages: list[PageBlocks]) -> tuple[int, int, int] | None:
    """截断参考文献，返回（起始页 1-based, 删除块数, 保留附录?1:0）。"""
    cut = find_reference_cut(pages)
    if cut is None:
        return None
    resume = _appendix_cut(pages, cut)

    page_index, block_index = cut
    removed = 0
    for index, page in enumerate(pages):
        if index < page_index:
            continue
        if index == page_index:
            if resume is not None and resume[0] == page_index:
                removed += max(0, resume[1] - block_index)
                page.blocks = page.blocks[resume[1]:]
            else:
                removed += len(page.blocks) - block_index
                # 标题之前的内容是正文，保留；从标题起全部丢弃
                page.blocks = page.blocks[:block_index]
                # 老式双栏排版里，「参考文献」标题可能在右栏顶部，左栏末尾
                # 还留着几条条目——它们排在前面的阅读顺序里，不会被上面的
                # 截断覆盖，这里再从页面末尾反向清一次。
                removed += _trim_trailing_reference_run(page)
            continue
        if resume is None or index < resume[0]:
            removed += len(page.blocks)
            page.blocks = []
        elif index == resume[0]:
            removed += resume[1]
            page.blocks = page.blocks[resume[1]:]

    return page_index + 1, removed, 1 if resume is not None else 0


def trim_leading_front_matter(pages: list[PageBlocks]) -> int:
    """删掉首页标题之前残留的刊头/水印碎片。

    老 PDF 的刊头常被拆成「第!> 卷」「ACTA」「No.」这类碎片，既不在固定的
    上下边缘带里，也无法按重复行匹配。首页标题取「第一块明显大于正文字号的
    非栏目名文本」；排在它前面、字号明显更小的块基本只剩刊头/水印。
    """
    if not pages:
        return 0
    page = pages[0]
    candidates = [
        block for block in page.blocks
        if block.text.strip() and block.y0 < page.height * 0.35 and block.font_size > 0
    ]
    if not candidates:
        return 0
    sizes = [block.font_size for block in page.blocks if block.font_size > 0]
    body_size = statistics.median(sizes) if sizes else 0.0
    # 取「第一块明显大于正文的文本」当标题，而不是全局最大：
    # 有些老 PDF 的标题被拆成两块，第二块字号反而略大；取最大会把第一行标题删掉。
    title = next(
        (
            block for block in candidates
            if len(block.text.strip()) >= 4
            and not _SECTION_LABEL_RE.match(block.text.strip())
            and (body_size <= 0 or block.font_size >= body_size * 1.15)
        ),
        None,
    )
    if title is None:
        title = max(candidates, key=lambda block: (block.font_size, len(block.text)))
    if len(title.text.strip()) < 4:
        return 0
    index = page.blocks.index(title)
    kept: list[TextBlock] = []
    removed = 0
    for position, block in enumerate(page.blocks):
        before_title = position < index
        tiny = block.font_size <= title.font_size * 0.82
        at_top = block.y1 <= page.height * 0.115
        if before_title and (at_top or tiny) and len(block.text.strip()) <= 120:
            removed += 1
            continue
        kept.append(block)
    page.blocks = kept
    return removed


@dataclass
class CleaningReport:
    pages: int = 0
    double_column_pages: int = 0
    table_pages: int = 0
    header_footer_blocks: int = 0
    front_matter_blocks: int = 0
    reference_blocks: int = 0
    reference_page: int = 0
    kept_appendix: bool = False
    ocr_pages: int = 0

    def log(self, logger, source: str) -> None:
        logger.info(
            "版面清洗 %s：%s 页（双栏 %s / 表格 %s / OCR %s），"
            "去页眉页脚 %s 块、首页刊头 %s 块，参考文献从第 %s 页截断（%s 块）%s",
            source,
            self.pages,
            self.double_column_pages,
            self.table_pages,
            self.ocr_pages,
            self.header_footer_blocks,
            self.front_matter_blocks,
            self.reference_page or "-",
            self.reference_blocks,
            "，保留附录" if self.kept_appendix else "",
        )
