"""用户管理接口：新增管理人员账号、配置功能权限、启停与重置密码。

统一角色后，用户管理只是权限目录中的 `users` 一项：
所有账号都是「管理人员」，能否进入本接口由 permissions 决定。
操作者只能授予自己已有的权限，也不能维护权限高于自己的账号。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response

from app.contexts.management.domain.model.admin import Admin, AdminIdentity
from app.contexts.management.domain.service.permissions import (
    PERMISSION_CATALOG,
    ROLE_LABEL,
    effective_permissions,
    normalize_role,
)
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import (
    AdminPasswordResetRequest,
    AdminUserCreateRequest,
    AdminUserItem,
    AdminUserList,
    AdminUserUpdateRequest,
    PermissionOption,
    PermissionOptionList,
)

router = APIRouter(prefix="/users", tags=["管理后台·用户管理"])

GUARDS = [Depends(require_permission("users")), Depends(require_management_storage)]


def _to_item(admin: Admin) -> AdminUserItem:
    return AdminUserItem(
        admin_id=admin.admin_id,
        username=admin.username,
        display_name=admin.display_name,
        role=normalize_role(admin.role),
        role_label=ROLE_LABEL,
        permissions=list(effective_permissions(admin.role, admin.permissions)),
        is_active=admin.is_active,
        created_at=admin.created_at,
        updated_at=admin.updated_at,
        last_login_at=admin.last_login_at,
    )


@router.get(
    "/permissions",
    response_model=PermissionOptionList,
    summary="可选功能权限清单",
    description="供配置界面渲染勾选项；权限键是后端校验使用的稳定标识。",
    dependencies=GUARDS,
)
def list_permissions() -> PermissionOptionList:
    return PermissionOptionList(
        items=[
            PermissionOption(key=key, label=label, description=description)
            for key, label, description in PERMISSION_CATALOG
        ]
    )


@router.get(
    "",
    response_model=AdminUserList,
    summary="用户列表（服务端分页 + 模糊查询）",
    description="keyword 同时匹配用户名、展示名与用户标识；total 为筛选后的真实总数。",
    dependencies=GUARDS,
)
def list_users(
    request: Request,
    keyword: str = Query(default="", max_length=64, description="用户名 / 展示名 / 标识"),
    is_active: bool | None = Query(default=None, description="启用状态"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
) -> AdminUserList:
    use_case = request.app.state.container.mgmt_list_admins
    items = use_case.execute(
        keyword=keyword, is_active=is_active, limit=limit, offset=offset
    )
    mapped = [_to_item(item) for item in items]
    total = use_case.count(keyword=keyword, is_active=is_active)
    return AdminUserList(total=max(total, len(mapped)), items=mapped)


@router.post(
    "",
    response_model=AdminUserItem,
    status_code=201,
    summary="新增用户",
    description="用户名统一小写保存；密码只存 PBKDF2 哈希，接口不会回传密码。",
    dependencies=GUARDS,
)
def create_user(
    payload: AdminUserCreateRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> AdminUserItem:
    admin = request.app.state.container.mgmt_create_admin_user.execute(
        username=payload.username,
        password=payload.password,
        display_name=payload.display_name,
        permissions=payload.permissions,
        operator=identity.username,
        actor_permissions=identity.permissions,
    )
    return _to_item(admin)


@router.patch(
    "/{admin_id}",
    response_model=AdminUserItem,
    summary="修改用户功能权限",
    description="所有账号均为管理人员；启用状态至少保留一个功能权限。",
    dependencies=GUARDS,
)
def update_user(
    admin_id: str,
    payload: AdminUserUpdateRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> AdminUserItem:
    admin = request.app.state.container.mgmt_update_admin_user.execute(
        admin_id,
        display_name=payload.display_name,
        permissions=payload.permissions,
        is_active=payload.is_active,
        operator=identity.username,
        actor_admin_id=identity.admin_id,
        actor_permissions=identity.permissions,
    )
    return _to_item(admin)


@router.post(
    "/{admin_id}/password",
    status_code=204,
    summary="重置用户密码",
    description="重置后该账号的所有登录会话立即失效。",
    dependencies=GUARDS,
)
def reset_password(
    admin_id: str,
    payload: AdminPasswordResetRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_reset_admin_password.execute(
        admin_id,
        payload.password,
        operator=identity.username,
        actor_permissions=identity.permissions,
    )
    return Response(status_code=204)


@router.delete(
    "/{admin_id}",
    status_code=204,
    summary="删除用户",
    description="不能删除当前登录账号，也不能删除最后一个拥有用户管理权限的账号。",
    dependencies=GUARDS,
)
def delete_user(
    admin_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_delete_admin_user.execute(
        admin_id,
        operator=identity.username,
        actor_admin_id=identity.admin_id,
        actor_permissions=identity.permissions,
    )
    return Response(status_code=204)
