"""配置查看与修改接口。敏感项只返回脱敏值。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import (
    ConfigItem,
    ConfigList,
    ConfigUpdateRequest,
)

router = APIRouter(prefix="/configs", tags=["管理后台·配置"])

GUARDS = [
    Depends(require_permission("config")),
    Depends(require_management_storage),
]


@router.get("", response_model=ConfigList, summary="配置列表（敏感项脱敏）", dependencies=GUARDS)
def list_configs(
    request: Request,
    keyword: str = Query(default="", max_length=128, description="键 / 值 / 说明模糊匹配"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
) -> ConfigList:
    page = request.app.state.container.mgmt_list_configs.execute(
        keyword=keyword, limit=limit, offset=offset
    )
    mapped = [ConfigItem(**item) for item in page["items"]]
    return ConfigList(total=int(page["total"]), items=mapped)


@router.patch(
    "/{key}",
    summary="修改白名单配置",
    description="覆盖值保存后立即生效；敏感配置不可修改。",
    dependencies=GUARDS,
)
def update_config(
    key: str,
    payload: ConfigUpdateRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> dict:
    return request.app.state.container.mgmt_update_config.execute(
        key, payload.value, operator=identity.username
    )
