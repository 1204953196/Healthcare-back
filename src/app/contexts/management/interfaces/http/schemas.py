"""管理端传输模型。

成功响应仍沿用现有风格：每个接口直接返回自己的模型，不套统一 envelope。
错误响应继续复用 consultation.schemas.ErrorResponse（{code, message}）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class AdminProfile(BaseModel):
    admin_id: str = Field(default="", description="用户标识")
    username: str = Field(description="登录用户名")
    role: str = Field(default="manager", description="角色：统一为 manager（管理人员）")
    role_label: str = Field(default="管理人员", description="角色中文名")
    display_name: str = "管理人员"
    permissions: list[str] = Field(
        default_factory=list, description="生效的功能权限键，所有账号均按此授权"
    )


class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class AdminLoginResponse(BaseModel):
    token: str = Field(description="登录令牌，仅本次响应返回")
    expires_at: datetime = Field(description="令牌过期时间")
    profile: AdminProfile


# --------------------------------------------------------------------------- #
# 用户管理
# --------------------------------------------------------------------------- #
class PermissionOption(BaseModel):
    key: str
    label: str
    description: str = ""


class PermissionOptionList(BaseModel):
    items: list[PermissionOption] = Field(default_factory=list)


class AdminUserItem(BaseModel):
    admin_id: str
    username: str
    display_name: str
    role: str
    role_label: str
    permissions: list[str] = Field(
        default_factory=list, description="生效权限，所有账号均按此授权"
    )
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_login_at: datetime | None = None


class AdminUserList(BaseModel):
    total: int
    items: list[AdminUserItem]


class AdminUserCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=64)
    permissions: list[str] = Field(
        min_length=1, description="至少一项；只能授予操作者自身具备的权限"
    )


class AdminUserUpdateRequest(BaseModel):
    display_name: str = Field(default="", max_length=64)
    permissions: list[str] = Field(
        default_factory=list, description="启用状态的账号至少保留一项权限"
    )
    is_active: bool = True


class AdminPasswordResetRequest(BaseModel):
    password: str = Field(min_length=8, max_length=128)


# --------------------------------------------------------------------------- #
# 节点管理子模块
# --------------------------------------------------------------------------- #
class NodePayload(BaseModel):
    label: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    properties: dict[str, str] = Field(default_factory=dict)


class NodeItem(NodePayload):
    change_id: str
    status: str
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class NodeList(BaseModel):
    total: int
    items: list[NodeItem]


class NodeBatchRequest(BaseModel):
    items: list[NodePayload] = Field(min_length=1, max_length=200)


class NodeImportError(BaseModel):
    row: int = Field(description="从第 1 条开始的行号")
    name: str = ""
    message: str


class NodeImportResult(BaseModel):
    total: int
    created: int
    failed: int
    items: list[NodeItem] = Field(default_factory=list)
    errors: list[NodeImportError] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 关系管理子模块
# --------------------------------------------------------------------------- #
class RelationPayload(BaseModel):
    source_label: str = Field(min_length=1, max_length=32)
    source_name: str = Field(min_length=1, max_length=128)
    type: str = Field(min_length=1, max_length=64)
    target_label: str = Field(default="", max_length=32, description="可省略，按关系类型回填")
    target_name: str = Field(min_length=1, max_length=128)


class RelationItem(RelationPayload):
    change_id: str
    status: str
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class RelationList(BaseModel):
    total: int
    items: list[RelationItem]


class RelationBatchRequest(BaseModel):
    items: list[RelationPayload] = Field(min_length=1, max_length=200)


class RelationImportError(BaseModel):
    row: int = Field(description="从第 1 条开始的行号")
    name: str = ""
    message: str


class RelationImportResult(BaseModel):
    total: int
    created: int
    failed: int
    items: list[RelationItem] = Field(default_factory=list)
    errors: list[RelationImportError] = Field(default_factory=list)


# 两个子模块共用的审核动作
ReviewAction = Literal["submit", "approve", "reject", "publish", "unpublish"]


class StatusActionRequest(BaseModel):
    action: ReviewAction
    note: str = Field(default="", max_length=512, description="审核意见或驳回原因")


# --------------------------------------------------------------------------- #
# 图谱实况（Neo4j 中已存在的节点与关系，只读）
# --------------------------------------------------------------------------- #
class GraphNodeItem(BaseModel):
    id: str = Field(description="Neo4j elementId，用于关联关系端点")
    label: str = Field(description="主要标签，取白名单标签优先")
    labels: list[str] = Field(default_factory=list, description="节点上的全部标签")
    name: str
    properties: dict[str, Any] = Field(default_factory=dict)
    relation_count: int = Field(default=0, description="本次返回的关系中与该节点相连的数量")


class GraphRelationItem(BaseModel):
    id: str = Field(description="Neo4j elementId")
    type: str = Field(description="Neo4j 中的真实关系类型")
    source_id: str
    source_label: str
    source_name: str
    target_id: str
    target_label: str
    target_name: str
    properties: dict[str, Any] = Field(default_factory=dict)


class GraphRelationTypeItem(BaseModel):
    type: str = Field(description="Neo4j 中实际存在的关系类型名")
    total: int = Field(description="该类型在 Neo4j 中的总条数")
    loaded: int = Field(default=0, description="本次快照中已加载的该类型条数")


class GraphSnapshotResponse(BaseModel):
    total_nodes: int
    total_relations: int
    nodes: list[GraphNodeItem] = Field(default_factory=list)
    relations: list[GraphRelationItem] = Field(default_factory=list)
    relation_types: list[GraphRelationTypeItem] = Field(default_factory=list)
    node_limit: int
    relation_limit: int


class GraphNodeList(BaseModel):
    total: int = Field(description="图谱中的节点总数，与本次 limit 无关")
    items: list[GraphNodeItem] = Field(default_factory=list)


class GraphRelationList(BaseModel):
    total: int = Field(description="图谱中的关系总数，与本次 limit 无关")
    items: list[GraphRelationItem] = Field(default_factory=list)


class GraphRelationTypeList(BaseModel):
    items: list[GraphRelationTypeItem] = Field(default_factory=list)


class GraphMutationResult(BaseModel):
    """图谱维护操作的实际影响，供前端给出「连带删除了多少关系」的提示。"""

    deleted_nodes: int = 0
    deleted_relationships: int = 0
    deleted_relation_changes: int = 0
    deleted_node_changes: int = 0


# --------------------------------------------------------------------------- #
# 文献
# --------------------------------------------------------------------------- #
class DocumentItem(BaseModel):
    filename: str
    doc_id: str = ""
    title: str = ""
    authors: str = ""
    publish_year: int = 0
    abstract: str = ""
    doi: str = ""
    content_hash: str = ""
    size_bytes: int = 0
    chunks: int = 0
    index_version: str = ""
    uploaded_by: str = ""
    status: str = "active"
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


class ChunkDocumentBrief(BaseModel):
    doc_id: str
    filename: str = ""
    title: str = ""
    index_version: str = ""
    chunks: int = Field(description="这篇文献当前的切片总数")


class ChunkItem(BaseModel):
    chunk_id: str
    doc_id: str = ""
    doc_title: str = ""
    filename: str = ""
    page: int = Field(default=0, description="切片所在 PDF 页码，从 1 开始")
    chunk_seq: int = Field(default=0, description="切片在全文中的序号，从 0 开始")
    chunk_index: int = Field(default=0, description="面向展示的切片序号，从 1 开始")
    total_chunks: int = 0
    text: str = ""
    text_length: int = 0


class ChunkList(BaseModel):
    document: ChunkDocumentBrief
    total: int = Field(description="当前筛选条件下的切片数")
    total_chunks: int = Field(description="该文献的切片总数")
    page: int
    page_size: int
    items: list[ChunkItem] = Field(default_factory=list)


class ChunkDetail(BaseModel):
    document: ChunkDocumentBrief
    chunk: ChunkItem
    prev_chunk_id: str = ""
    next_chunk_id: str = ""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class ConfigItem(BaseModel):
    key: str
    value: str = Field(description="当前生效值；敏感项已脱敏")
    sensitive: bool = False
    editable: bool = False
    override: str | None = None
    restart_required: bool = Field(default=False, description="保存后需重启进程才完全生效")
    requires_index_rebuild: bool = Field(default=False, description="保存后需重建文献索引")
    group: str = Field(default="其他", description="前端分组：检索/上下文/缓存/对话/模型/功能开关/连接")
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
    model: dict[str, Any] = Field(default_factory=dict)


class ModelResetResponse(BaseModel):
    reset: bool
    detail: str = ""
    configured: bool = False
    model: str = ""
    circuit_open: bool = False
    failures: int = 0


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


class LogItem(BaseModel):
    time: str
    level: str
    logger: str
    message: str
    has_exception: bool = False


class LogList(BaseModel):
    total: int
    items: list[LogItem] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 问答排查
# --------------------------------------------------------------------------- #
class AnswerTraceItem(BaseModel):
    answer_id: str
    conversation_id: str = ""
    turn_index: int = 0
    question: str = ""
    answer_preview: str = ""
    answer_status: str = ""
    reliability: str = ""
    notice: str = ""
    operator: str = ""
    used_model: bool = False
    interrupted: bool = False
    created_at: datetime | None = None
    trace: dict[str, Any] = Field(default_factory=dict)
    grounding: dict[str, Any] = Field(default_factory=dict)


class AnswerTraceList(BaseModel):
    total: int
    items: list[AnswerTraceItem] = Field(default_factory=list)


class AnswerTraceDetail(AnswerTraceItem):
    answer: str = ""
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class AuditList(BaseModel):
    total: int
    items: list[AuditItem]


# --------------------------------------------------------------------------- #
# 本体（知识类型注册表，TC-074）
# --------------------------------------------------------------------------- #
class OntologyLabelItem(BaseModel):
    label: str = Field(description="Cypher 标签名，例如 Vaccine")
    display_name: str = Field(default="", description="给管理人员看的中文名")
    properties: list[str] = Field(default_factory=list, description="该类型可维护的属性")
    builtin: bool = Field(default=False, description="是否内置类型（内置类型不可删除）")


class OntologyLabelList(BaseModel):
    total: int
    items: list[OntologyLabelItem] = Field(default_factory=list)


class CreateOntologyLabelRequest(BaseModel):
    label: str = Field(min_length=2, max_length=32, description="标签名，字母开头")
    display_name: str = Field(default="", max_length=32)
    properties: list[str] = Field(default_factory=lambda: ["desc"], max_length=8)
