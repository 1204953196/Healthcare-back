"""配置查看与修改接口。敏感项只返回脱敏值。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.schemas import (
    ConfigItem,
    ConfigList,
    ConfigUpdateRequest,
)

router = APIRouter(prefix="/configs", tags=["管理后台·配置"])

GUARDS = [Depends(require_admin), Depends(require_management_storage)]


@router.get("", response_model=ConfigList, summary="配置列表（敏感项脱敏）", dependencies=GUARDS)
def list_configs(request: Request) -> ConfigList:
    items = request.app.state.container.mgmt_list_configs.execute()
    mapped = [ConfigItem(**item) for item in items]
    return ConfigList(total=len(mapped), items=mapped)


@router.patch(
    "/{key}",
    summary="修改白名单配置",
    description="覆盖值下次启动生效；敏感配置不可修改。",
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
