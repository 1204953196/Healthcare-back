"""回答依据（Evidence）——值对象。

需求 8.6.3 / 14.8 要求：回答必须能说清依据，并且能追溯来源。
所以每一段依据都要记：从哪来、依据是什么、一句话摘要。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class EvidenceKind(str, Enum):
    GRAPH = "知识图谱"
    LITERATURE = "医学文献"
    RULE = "业务规则"


@dataclass(frozen=True)
class Evidence:
    """一条可展示给咨询人员的依据。

    后面四个字段是接 RAG 之后加的，全部带默认值：图谱依据用不到它们，
    老数据、老测试也就不必改。它们存在的意义是让「依据」能被机器追溯——
    chunk_id 指回知识库里具体那一块，score 说明它有多贴题，
    verified 说明它是否经过结构化核验（图谱=True，文献=False）。
    """

    kind: EvidenceKind
    title: str  # 依据的名字，例如「高血压 —表现为→ 头晕」
    summary: str = ""  # 一句话说明，避免把大段原文塞进响应
    source: str = ""  # 来源标识，例如图谱库名、文献标题
    chunk_id: str = ""  # 知识块标识（仅文献类有）
    page: int = 0  # 原文页码（仅文献类有）
    score: float = 0.0  # 检索相关性，0~1
    verified: bool = True  # 是否属于经过结构化核验的事实
    # 附加说明，默认空。目前用于「疾病→用药」答案里给每个药补上生产厂商
    # （例：note=「生产厂商：999、长春普华」）。不影响依据去重键 (title, summary)，
    # 也不参与「查看更多」翻页重放，只影响正文/依据清单的呈现。
    note: str = ""

    def to_display(self) -> str:
        """拼成给人看的一行字。"""
        parts = [p for p in (self.summary, self.note) if p]
        if parts:
            return f"{self.title}（{'；'.join(parts)}）"
        return self.title

    @property
    def is_literature(self) -> bool:
        return self.kind is EvidenceKind.LITERATURE


@dataclass(frozen=True)
class EvidenceBundle:
    """一组依据，附带「够不够用」的判断结果。"""

    items: list[Evidence] = field(default_factory=list)

    # 知识库里真正命中的总条数。查询通常会截断（比如皮肤科挂着六百多个疾病，
    # 一次全倒出来没法看），所以「给了几条」和「一共有几条」必须分开记，
    # 否则回答里那句「另有 N 项未列出」就会算错。
    total: int | None = None

    def __bool__(self) -> bool:
        return bool(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def add(self, evidence: Evidence) -> "EvidenceBundle":
        """返回新实例，保持不可变。"""
        return EvidenceBundle(items=[*self.items, evidence], total=self.total)

    def extend(self, others: list[Evidence]) -> "EvidenceBundle":
        return EvidenceBundle(items=[*self.items, *others], total=self.total)

    def with_total(self, total: int) -> "EvidenceBundle":
        return EvidenceBundle(items=self.items, total=total)

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def known_total(self) -> int:
        """展示时用的总数：没记就按现有条数算。"""
        return self.total if self.total is not None else len(self.items)
