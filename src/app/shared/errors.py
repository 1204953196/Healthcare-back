"""异常体系。

设计原则：异常携带「给用户看的话」，而不是技术细节。

需求 14.5.4 / ACC-031 明确要求：普通用户不能看到内部查询语句、数据库错误、
模块名、堆栈信息。所以每个异常都自带 user_message，接口层直接用它回包。
"""

from __future__ import annotations


class AppError(Exception):
    """所有可预期异常的基类。

    code       —— 给前端和日志用的稳定标识，不随文案变化
    user_message —— 直接返回给咨询人员的提示，必须是人话
    http_status —— 接口层用它决定状态码
    """

    code: str = "internal_error"
    http_status: int = 500
    user_message: str = "服务暂时不可用，请稍后再试。"

    def __init__(self, user_message: str | None = None, *, detail: str | None = None) -> None:
        if user_message:
            self.user_message = user_message
        # detail 只进日志，不返回给调用方
        self.detail = detail
        super().__init__(self.user_message)


class InvalidQuestionError(AppError):
    """问题为空、过长或不合法。"""

    code = "invalid_question"
    http_status = 400
    user_message = "请补充要咨询的问题内容。"


class AnswerNotFoundError(AppError):
    """问答记录不存在。"""

    code = "answer_not_found"
    http_status = 404
    user_message = "没有找到这条问答记录。"


class ConversationNotFoundError(AppError):
    """会话不存在（已删除、或 id 传错）。"""

    code = "conversation_not_found"
    http_status = 404
    user_message = "这段会话不存在，可能已被删除，请新建一个会话继续。"


class KnowledgeSourceUnavailableError(AppError):
    """知识来源（图谱 / 文献）整体不可用，且没有兜底可用。"""

    code = "knowledge_unavailable"
    http_status = 503
    user_message = "知识服务暂时不可用，请稍后再试。"


# --------------------------------------------------------------------------- #
# 管理端
# --------------------------------------------------------------------------- #
class AdminAuthError(AppError):
    """登录会话缺失、过期或已撤销。"""

    code = "admin_unauthorized"
    http_status = 401
    user_message = "登录已失效，请重新登录。"


class AdminNotConfiguredError(AppError):
    """账号登录依赖的持久化存储未启用。"""

    code = "admin_not_configured"
    http_status = 503
    user_message = "管理后台账号体系未启用，请联系管理员配置持久化存储。"


class AdminLoginFailedError(AppError):
    """用户名或密码不匹配。不区分账号是否存在，避免账号枚举。"""

    code = "admin_login_failed"
    http_status = 401
    user_message = "用户名或密码错误，或账号已停用。"


class AdminAccountExistsError(AppError):
    """创建账号时用户名重复。"""

    code = "admin_account_exists"
    http_status = 409
    user_message = "该用户名已存在，请换一个用户名。"


class AdminPermissionDeniedError(AppError):
    """当前账号没有访问该管理模块的权限。"""

    code = "admin_permission_denied"
    http_status = 403
    user_message = "当前账号没有该功能的操作权限，请联系拥有该权限的管理人员。"


class AdminUserNotFoundError(AppError):
    """要维护的管理人员账号不存在。"""

    code = "admin_user_not_found"
    http_status = 404
    user_message = "没有找到这个用户，可能已被删除。"


class AdminUserOperationError(AppError):
    """用户维护操作不合法（角色 / 权限 / 自我保护等）。"""

    code = "admin_user_operation_failed"
    http_status = 400
    user_message = "该用户操作无法执行，请检查填写内容。"


class AdminLastAdminError(AppError):
    """系统必须至少保留一个拥有用户管理权限的启用账号。"""

    code = "admin_last_admin"
    http_status = 409
    user_message = "系统至少需要保留一个启用且拥有用户管理权限的管理人员。"


class ManagementStorageUnavailableError(AppError):
    """管理端依赖持久化存储，但当前未开启 / 未配置。"""

    code = "management_storage_unavailable"
    http_status = 503
    user_message = "管理数据存储不可用，请检查持久化配置。"


class KnowledgeChangeNotFoundError(AppError):
    code = "knowledge_change_not_found"
    http_status = 404
    user_message = "没有找到这条知识变更记录。"


class GraphItemNotFoundError(AppError):
    """要维护的图谱节点 / 关系不存在（可能已被其他人删除）。"""

    code = "graph_item_not_found"
    http_status = 404
    user_message = "没有找到这条图谱记录，可能已被删除，请刷新后重试。"


class GraphMutationError(AppError):
    """图谱写入失败：连接不可用或数据状态与预期不一致。"""

    code = "graph_mutation_failed"
    http_status = 503
    user_message = "图谱维护失败，请检查图谱连接后重试。"


class InvalidKnowledgeTransitionError(AppError):
    """审核状态机不允许的动作。"""

    code = "invalid_transition"
    http_status = 409
    user_message = "当前状态不支持该操作，请刷新后重试。"


class InvalidKnowledgePayloadError(AppError):
    """知识条目内容不合法（标签、关系、字段不在白名单内）。"""

    code = "invalid_knowledge_payload"
    http_status = 400
    user_message = "知识内容格式不正确，请检查名称、字段与关系类型。"


class NodeNameConflictError(AppError):
    """同一标签下已有同名节点草稿；发布时 MERGE 会静默合并，必须提前拦截。"""

    code = "node_name_conflict"
    http_status = 409
    user_message = "同名节点草稿已存在，请修改名称或先删除原草稿。"


class DocumentNotFoundError(AppError):
    code = "document_not_found"
    http_status = 404
    user_message = "没有找到这份文献。"


class ChunkNotFoundError(AppError):
    """切片不存在或已随索引重建失效。"""

    code = "chunk_not_found"
    http_status = 404
    user_message = "没有找到这个切片，可能已随索引重建发生变化。"


class InvalidDocumentError(AppError):
    code = "invalid_document"
    http_status = 400
    user_message = "只支持上传 PDF 文献，且单个文件不能超过 20 MB。"


class ConfigKeyNotAllowedError(AppError):
    code = "config_key_not_allowed"
    http_status = 400
    user_message = "该配置项不允许在管理端修改。"


class IndexRebuildError(AppError):
    code = "index_rebuild_failed"
    http_status = 503
    user_message = "索引重建失败，本次文件变更已撤销，请稍后重试。"
