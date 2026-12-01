"""请求 / 响应模型。

放在接口层而不是领域层：它们是「传输格式」，会随前端需求变，
而领域模型只随业务规则变。两者分开，改接口就不会牵动业务。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class DependencyHealth(BaseModel):
    name: str = Field(description="依赖名称")
    healthy: bool = Field(description="是否可用")
    detail: str = Field(default="", description="不可用时的简短原因")


class HealthResponse(BaseModel):
    service: str
    version: str
    env: str
    status: Literal["ok", "degraded", "down"] = Field(
        description="ok=全部正常；degraded=增强能力有故障但问答可用；down=问答主链路不可用",
    )
    dependencies: list[DependencyHealth]


class ErrorResponse(BaseModel):
    """统一错误响应。刻意只给 code + message，不带技术细节（ACC-031）。"""

    code: str
    message: str


# --------------------------------------------------------------------------- #
# 问答
# --------------------------------------------------------------------------- #
class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500, description="咨询人员输入的自然语言问题")
    operator: str = Field(default="", max_length=64, description="提问的咨询人员，当前版本可留空")


class EvidenceItem(BaseModel):
    kind: str = Field(description="依据类型：知识图谱 / 医学文献 / 业务规则")
    title: str = Field(description="依据标题，例如某个症状名")
    summary: str = Field(default="", description="依据摘要")
    source: str = Field(default="", description="来源标识，便于追溯")


class AskResponse(BaseModel):
    answer_id: str
    question: str
    answer: str = Field(description="系统组织的回答，供咨询人员参考")
    answer_status: Literal["answered", "insufficient", "degraded", "failed"] = Field(
        description="answered=正常作答；insufficient=依据不足；degraded=降级作答；failed=失败",
    )
    reliability: Literal["supported", "partial", "insufficient"] = Field(
        description="依据可靠性：supported 有支撑；partial 部分支撑；insufficient 依据不足",
    )
    notice: str = Field(default="", description="给咨询人员看的提示，例如「依据不足，请核实」")
    evidence: list[EvidenceItem] = Field(default_factory=list, description="回答所依据的事实")
    needs_human_check: bool = Field(description="是否建议人工重点核对")
    review_status: Literal["pending", "approved", "rejected"] = Field(description="审核状态")
    created_at: datetime


# --------------------------------------------------------------------------- #
# 历史与审核
# --------------------------------------------------------------------------- #
class AnswerRecord(BaseModel):
    """一条完整的问答记录，比 AskResponse 多出审核相关字段。"""

    answer_id: str
    question: str
    answer: str
    answer_status: Literal["answered", "insufficient", "degraded", "failed"]
    reliability: Literal["supported", "partial", "insufficient"]
    notice: str = ""
    evidence: list[EvidenceItem] = Field(default_factory=list)
    needs_human_check: bool
    operator: str = ""

    review_status: Literal["pending", "approved", "rejected"]
    final_reply: str = Field(default="", description="审核定稿后的对外回复")
    reviewer: str = ""
    reviewed_at: datetime | None = None

    created_at: datetime


class AnswerRecordList(BaseModel):
    total: int
    items: list[AnswerRecord]


class ReviewRequest(BaseModel):
    action: Literal["approve", "reject"] = Field(description="approve=通过并定稿；reject=驳回")
    reviewer: str = Field(min_length=1, max_length=64, description="审核人")
    content: str = Field(
        default="",
        max_length=2000,
        description="approve 时可填最终回复（留空则沿用系统回答）；reject 时填驳回原因",
    )
