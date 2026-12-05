"""运行总览、缓存运维与审计接口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import (
    AuditItem,
    AuditList,
    CacheClearResponse,
    LogItem,
    LogList,
    ModelResetResponse,
    RuntimeStatus,
)

router = APIRouter(prefix="/runtime", tags=["管理后台·运维"])


@router.get(
    "/status",
    response_model=RuntimeStatus,
    summary="运行总览",
    description="复用咨询侧 CheckHealth 与索引 manifest，不另做一套健康判定。",
    dependencies=[Depends(require_permission("overview"))],
)
def runtime_status(request: Request) -> RuntimeStatus:
    return RuntimeStatus(**request.app.state.container.mgmt_runtime_status.execute())


@router.post(
    "/cache/clear",
    response_model=CacheClearResponse,
    summary="清空重复问题缓存",
    dependencies=[Depends(require_permission("overview"))],
)
def clear_cache(
    request: Request, identity: AdminIdentity = Depends(require_admin)
) -> CacheClearResponse:
    return CacheClearResponse(
        **request.app.state.container.mgmt_clear_cache.execute(operator=identity.username)
    )


@router.post(
    "/model/reset",
    response_model=ModelResetResponse,
    summary="手动恢复模型熔断",
    description="换完密钥或确认模型恢复后调用，下一个请求立即重新尝试模型。",
    dependencies=[Depends(require_permission("overview"))],
)
def reset_model_circuit(
    request: Request, identity: AdminIdentity = Depends(require_admin)
) -> ModelResetResponse:
    return ModelResetResponse(
        **request.app.state.container.mgmt_reset_model.execute(operator=identity.username)
    )


@router.get(
    "/logs",
    response_model=LogList,
    summary="运行日志（进程内有界缓冲）",
    description="按最低级别与关键词查询最近日志；不读磁盘，不返回堆栈原文。",
    dependencies=[Depends(require_permission("overview"))],
)
def list_runtime_logs(
    request: Request,
    level: str = Query(default="", max_length=16, description="最低级别：DEBUG/INFO/WARNING/ERROR"),
    keyword: str = Query(default="", max_length=128),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> LogList:
    result = request.app.state.container.mgmt_list_logs.execute(
        level=level, keyword=keyword, limit=limit, offset=offset
    )
    return LogList(
        total=int(result["total"]),
        items=[LogItem(**item) for item in result["items"]],
    )


@router.get(
    "/audit-logs",
    response_model=AuditList,
    summary="管理操作审计",
    dependencies=[
        Depends(require_permission("audit")),
        Depends(require_management_storage),
    ],
)
def list_audit_logs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    action: str = Query(default="", max_length=64, description="动作精确匹配"),
    keyword: str = Query(default="", max_length=128, description="动作/操作人/对象/摘要模糊匹配"),
) -> AuditList:
    use_case = request.app.state.container.mgmt_list_audit
    rows = use_case.execute(
        limit=limit, offset=offset, action=action, keyword=keyword
    )
    mapped = [AuditItem(**row) for row in rows]
    total = use_case.count(action=action, keyword=keyword)
    return AuditList(total=max(total, len(mapped)), items=mapped)
