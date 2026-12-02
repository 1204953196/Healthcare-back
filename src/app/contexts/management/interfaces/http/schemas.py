"""管理端传输模型。

成功响应仍沿用现有风格：每个接口直接返回自己的模型，不套统一 envelope。
错误响应继续复用 consultation.schemas.ErrorResponse（{code, message}）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class AdminProfile(BaseModel):
    username: str = Field(description="登录用户名")
    role: str = Field(description="角色，当前只有 admin")
    display_name: str = "系统管理员"


class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class AdminLoginResponse(BaseModel):
    token: str = Field(description="登录令牌，仅本次响应返回")
    expires_at: datetime = Field(description="令牌过期时间")
    profile: AdminProfile


# --------------------------------------------------------------------------- #
# 知识变更
# --------------------------------------------------------------------------- #
class RelationItem(BaseModel):
    type: str
    target_label: str
    target_name: str


class KnowledgePayload(BaseModel):
    label: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    properties: dict[str, str] = Field(default_factory=dict)
    relations: list[RelationItem] = Field(default_factory=list)


class KnowledgeItem(KnowledgePayload):
    change_id: str
    status: str
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class KnowledgeList(BaseModel):
    total: int
    items: list[KnowledgeItem]


class KnowledgeBatchRequest(BaseModel):
    items: list[KnowledgePayload] = Field(min_length=1, max_length=200)


class KnowledgeImportError(BaseModel):
    row: int = Field(description="从第 1 条开始的行号")
    name: str = ""
    message: str


class KnowledgeImportResult(BaseModel):
    total: int
    created: int
    failed: int
    items: list[KnowledgeItem] = Field(default_factory=list)
    errors: list[KnowledgeImportError] = Field(default_factory=list)


ReviewAction = Literal["submit", "approve", "reject", "publish", "unpublish"]


class StatusActionRequest(BaseModel):
    action: ReviewAction
    note: str = Field(default="", max_length=512, description="审核意见或驳回原因")


# --------------------------------------------------------------------------- #
# 文献
# --------------------------------------------------------------------------- #
class DocumentItem(BaseModel):
    filename: str
    size_bytes: int = 0
    chunks: int = 0
    index_version: str = ""
    uploaded_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DocumentList(BaseModel):
    total: int
    items: list[DocumentItem]


class IndexInfo(BaseModel):
    version: str
    chunks: int
    documents: int
    built_at: str = ""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class ConfigItem(BaseModel):
    key: str
    value: str = Field(description="敏感项已脱敏")
    sensitive: bool = False
    editable: bool = False
    override: str | None = None
    restart_required: bool = False
    description: str = ""


class ConfigList(BaseModel):
    total: int
    items: list[ConfigItem]


class ConfigUpdateRequest(BaseModel):
    value: str = Field(min_length=1, max_length=512)


# --------------------------------------------------------------------------- #
# 运行与审计
# --------------------------------------------------------------------------- #
class CacheStats(BaseModel):
    enabled: bool
    size: int
    namespace: str


class RuntimeStatus(BaseModel):
    health: dict[str, Any]
    index: dict[str, Any]
    cache: CacheStats


class CacheClearResponse(CacheStats):
    cleared: int


class AuditItem(BaseModel):
    log_id: str
    operator: str
    action: str
    target_type: str
    target_id: str
    detail: str
    created_at: datetime


class AuditList(BaseModel):
    total: int
    items: list[AuditItem]
