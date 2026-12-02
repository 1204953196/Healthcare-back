"""管理端访问控制。

管理人员用账号密码登录后拿到服务端会话令牌，请求头仍是 X-Admin-Token，
因此现有管理接口无需改请求协议。静态令牌入口已移除。
"""
from __future__ import annotations

from fastapi import Header, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.shared.errors import ManagementStorageUnavailableError


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> AdminIdentity:
    container = request.app.state.container
    return container.mgmt_resolve_identity.execute(x_admin_token)


def require_management_storage(request: Request) -> None:
    """管理端的流程数据存在 MySQL；没开持久化就明确拒绝，不悄悄写内存。"""
    container = request.app.state.container
    if not container.settings.features.persistence or not container.mysql.configured:
        raise ManagementStorageUnavailableError()
