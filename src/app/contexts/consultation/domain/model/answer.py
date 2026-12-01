"""回答（Answer）——聚合根。

一条回答完整记录了「问了什么、答了什么、依据是什么、谁审的」。
审核规则放在实体内部（充血模型），而不是散落在 service 里：

    只有「待审核」的回答才能被审核；
    审核必须留下最终回复内容；
    驳回必须说明原因。

这样无论从 HTTP 还是以后的批量脚本进来，规则都只有一份。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle
from app.shared.errors import ReviewConflictError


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


class ReviewStatus(str, Enum):
    """审核状态。咨询人员审核完才会给到最终用户。"""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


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

    review_status: ReviewStatus = ReviewStatus.PENDING
    final_reply: str = ""  # 审核后真正发给用户的话
    reviewer: str = ""
    reviewed_at: datetime | None = None
    created_at: datetime | None = None

    # ---------------------------------------------------------------- 领域行为
    def approve(self, reviewer: str, final_reply: str) -> None:
        """通过审核，并定稿对外回复。"""
        if self.review_status is not ReviewStatus.PENDING:
            raise ReviewConflictError("这条回答已经审核过了。")

        reply = (final_reply or "").strip()
        if not reply:
            # 咨询人员偷懒没写，就沿用系统回答——但一定要有内容
            reply = self.content.strip()
        if not reply:
            raise ReviewConflictError("回复内容不能为空。")

        self.review_status = ReviewStatus.APPROVED
        self.final_reply = reply
        self.reviewer = reviewer
        self.reviewed_at = datetime.now()

    def reject(self, reviewer: str, reason: str) -> None:
        """驳回：不采纳系统回答，需重新咨询。"""
        if self.review_status is not ReviewStatus.PENDING:
            raise ReviewConflictError("这条回答已经审核过了。")

        self.review_status = ReviewStatus.REJECTED
        self.final_reply = (reason or "").strip()
        self.reviewer = reviewer
        self.reviewed_at = datetime.now()

    # ---------------------------------------------------------------- 便捷判断
    @property
    def needs_human_check(self) -> bool:
        """可靠性不足或降级产出的回答，提醒咨询人员重点核对。"""
        return self.reliability is not Reliability.SUPPORTED or self.status is not AnswerStatus.ANSWERED

    @property
    def evidence_titles(self) -> list[str]:
        return [item.to_display() for item in self.evidence.items]

    def add_evidence(self, items: list[Evidence]) -> None:
        self.evidence = self.evidence.extend(items)
