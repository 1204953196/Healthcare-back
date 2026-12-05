"""回答（Answer）——聚合根。

一条回答完整记录了「问了什么、答了什么、依据是什么」。回答即系统直接
呈现给用户的最终内容，不再有人工审核环节。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle
from app.contexts.consultation.domain.model.retrieval import Citation


class AnswerStatus(str, Enum):
    """回答的产出状态（对应接口响应里的 answer_status）。"""

    ANSWERED = "answered"  # 正常作答
    INSUFFICIENT = "insufficient"  # 依据不足，明确告知
    DEGRADED = "degraded"  # 主链路降级后作答（例如只有图谱、没有文献）
    FAILED = "failed"  # 彻底失败，只能给提示


class Reliability(str, Enum):
    """依据可靠性（对应需求 FR-023）。"""

    SUPPORTED = "supported"  # 每条结论都有依据支撑
    PARTIAL = "partial"  # 部分内容有依据
    INSUFFICIENT = "insufficient"  # 依据不足，必须提示


@dataclass
class Answer:
    """一条问答记录。"""

    answer_id: str
    question: str
    content: str
    status: AnswerStatus
    reliability: Reliability
    notice: str = ""  # 给咨询人员的提示语，例如「依据不足，请核实」
    evidence: EvidenceBundle = field(default_factory=EvidenceBundle)
    operator: str = ""  # 提问的咨询人员

    created_at: datetime | None = None

    # RAG 链路的可观测字段。存 dict 而不是强类型，是为了让领域模型不依赖
    # 检索实现的结构；自 Phase 1 起随回答一起落库，管理端「问答排查」直接读取。
    rag_trace: dict = field(default_factory=dict)  # 检索执行情况：命中数、最高分、索引版本
    grounding: dict = field(default_factory=dict)  # 生成结果的接地校验结论
    used_model: bool = False  # 正文是否由模型生成（False = 模板）

    # 会话归属。改造前一条回答就是一次独立提问，所以这两个字段缺省为空，
    # 历史数据读出来也不会报错——它们只描述「属于哪段对话的第几轮」。
    conversation_id: str = ""
    turn_index: int = 0
    # 流式生成中途断掉（用户点了停止、或连接断了）。这种记录仍要留下，
    # 否则咨询人员会以为刚才那段回答凭空消失；但要标出来，避免被当成完整作答。
    interrupted: bool = False

    # ---------------------------------------------------------------- 便捷判断
    @property
    def needs_human_check(self) -> bool:
        """可靠性不足或降级产出的回答，提醒咨询人员重点核对。"""
        return self.reliability is not Reliability.SUPPORTED or self.status is not AnswerStatus.ANSWERED

    @property
    def evidence_titles(self) -> list[str]:
        return [item.to_display() for item in self.evidence.items]

    @property
    def page_items(self) -> int:
        """依据清单里参与「查看更多」翻页的图谱条数。

        清单里除了翻页池（第一步查到的候选疾病），还可能混着不参与翻页的条目：
        多步编排第二步查到的饮食依据、文献摘录、图谱召回补充。它们实实在在占着
        清单的位置，却不在翻页池里——翻页偏移按「已展示条数」算就会跳过几条疾病，
        用户永远看不到。总条数与翻页位置都要按这个数换算。

        老记录没有这个数，按「清单里全是池内条目」处理，行为与从前一致。
        """
        try:
            value = int((self.rag_trace or {}).get("page_items") or 0)
        except (TypeError, ValueError):
            value = 0
        return value or len(self.evidence.items)

    @property
    def citations(self) -> list[Citation]:
        """回答里 [n] 指向的依据清单。

        编号直接由依据顺序推导，不单独存储——存储意味着两份数据可能不同步，
        而「正文引了 3 段、依据挂了 5 条」正是 RAG 最典型的对不上账。
        """
        return [
            Citation.from_evidence(index, item)
            for index, item in enumerate(self.evidence.items, start=1)
        ]

    def add_evidence(self, items: list[Evidence]) -> None:
        self.evidence = self.evidence.extend(items)
