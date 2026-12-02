"""运行总览、缓存运维与审计接口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.schemas import (
    AuditItem,
    AuditList,
    CacheClearResponse,
    RuntimeStatus,
)

router = APIRouter(prefix="/runtime", tags=["管理后台·运维"])


@router.get(
    "/status",
    response_model=RuntimeStatus,
    summary="运行总览",
    description="复用咨询侧 CheckHealth 与索引 manifest，不另做一套健康判定。",
    dependencies=[Depends(require_admin)],
)
def runtime_status(request: Request) -> RuntimeStatus:
    return RuntimeStatus(**request.app.state.container.mgmt_runtime_status.execute())


@router.post(
    "/cache/clear",
    response_model=CacheClearResponse,
    summary="清空重复问题缓存",
    dependencies=[Depends(require_admin)],
)
def clear_cache(
    request: Request, identity: AdminIdentity = Depends(require_admin)
) -> CacheClearResponse:
    return CacheClearResponse(
        **request.app.state.container.mgmt_clear_cache.execute(operator=identity.username)
    )


@router.get(
    "/audit-logs",
    response_model=AuditList,
    summary="管理操作审计",
    dependencies=[Depends(require_admin), Depends(require_management_storage)],
)
def list_audit_logs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    action: str = Query(default="", max_length=64),
) -> AuditList:
    rows = request.app.state.container.mgmt_list_audit.execute(limit=limit, action=action)
    mapped = [AuditItem(**row) for row in rows]
    return AuditList(total=len(mapped), items=mapped)
