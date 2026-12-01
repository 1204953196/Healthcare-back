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


class KnowledgeSourceUnavailableError(AppError):
    """知识来源（图谱 / 文献）整体不可用，且没有兜底可用。"""

    code = "knowledge_unavailable"
    http_status = 503
    user_message = "知识服务暂时不可用，请稍后再试。"


class ReviewConflictError(AppError):
    """记录的审核状态不允许当前操作（例如重复审核）。"""

    code = "review_conflict"
    http_status = 409
    user_message = "这条回答已经处理过，请刷新后查看。"
