"""管理端用户管理用例：列表、新增、授权、启停、重置密码与删除。

统一为「管理人员」单一角色后，用户管理本身也只是一项功能权限（users）。
除了账号可用性，还必须守住三条边界：

- 任何人都不能授予自己不具备的权限，也不能维护权限高于自己的账号；
- 至少保留一个启用且拥有 users 权限的账号，否则下一次就没人能进后台；
- 当前登录账号不能停用自己，也不能移除自己的用户管理权限。

权限变更立即生效：会话解析每次都会 JOIN 账号表读取最新权限。
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime

from app.contexts.management.domain.model.admin import Admin
from app.contexts.management.domain.port.admin import AdminRepository, AdminSessionRepository
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.service.password import (
    hash_password,
    validate_username,
)
from app.contexts.management.domain.service.permissions import (
    PERMISSION_USERS,
    ROLE_MANAGER,
    effective_permissions,
    normalize_permissions,
)
from app.shared.errors import (
    AdminAccountExistsError,
    AdminLastAdminError,
    AdminUserNotFoundError,
    AdminUserOperationError,
)

PAGE_MAX = 200


def _page_args(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), PAGE_MAX)), max(0, int(offset))


def _effective_set(admin: Admin) -> set[str]:
    return set(effective_permissions(admin.role, admin.permissions))


def _active_users_manager_count(admins: AdminRepository) -> int | None:
    """启用的、拥有用户管理权限的账号数；仓储不支持统计时返回 None。"""
    counter = getattr(admins, "count_active_with_permission", None)
    if counter is None:
        return None
    try:
        return int(counter(PERMISSION_USERS))
    except TypeError:
        return None


def _ensure_actor_can_manage(
    target: Admin, actor_permissions: Iterable[str] | None
) -> None:
    """不能维护权限高于自己的账号，否则重置密码即可提权。"""
    if actor_permissions is None:
        return
    if not _effective_set(target) <= set(actor_permissions):
        raise AdminUserOperationError("不能维护权限高于当前账号的用户。")


def _ensure_grant_within_actor(
    requested: Iterable[str], actor_permissions: Iterable[str] | None
) -> None:
    if actor_permissions is None:
        return
    if not set(requested) <= set(actor_permissions):
        raise AdminUserOperationError("不能授予当前账号自身不具备的功能权限。")


class ListAdminUsers:
    def __init__(self, admins: AdminRepository) -> None:
        self._admins = admins

    def execute(
        self,
        keyword: str = "",
        is_active: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Admin]:
        limit, offset = _page_args(limit, offset)
        return self._admins.list(
            keyword=(keyword or "").strip(),
            is_active=is_active,
            limit=limit,
            offset=offset,
        )

    def count(self, keyword: str = "", is_active: bool | None = None) -> int:
        counter = getattr(self._admins, "count", None)
        if counter is None:
            return 0
        return int(counter(keyword=(keyword or "").strip(), is_active=is_active))


class CreateAdminUser:
    def __init__(self, admins: AdminRepository, audit: AuditRepository) -> None:
        self._admins = admins
        self._audit = audit

    def execute(
        self,
        username: str,
        password: str,
        display_name: str = "",
        permissions: list[str] | tuple[str, ...] | None = None,
        operator: str = "system",
        actor_permissions: Iterable[str] | None = None,
    ) -> Admin:
        try:
            name = validate_username(username)
            password_hash = hash_password(password)
        except ValueError as exc:
            raise AdminUserOperationError(str(exc)) from exc

        if self._admins.find_by_username(name) is not None:
            raise AdminAccountExistsError()

        granted = normalize_permissions(permissions)
        if not granted:
            raise AdminUserOperationError("启用状态的账号至少需要一个功能权限。")
        _ensure_grant_within_actor(granted, actor_permissions)

        now = datetime.now()
        admin = Admin(
            admin_id=uuid.uuid4().hex,
            username=name,
            display_name=(display_name or "").strip()[:64] or name,
            role=ROLE_MANAGER,
            permissions=granted,
            password_hash=password_hash,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self._admins.create(admin)
        self._audit.append(
            "admin.user_created",
            "admin",
            admin.admin_id,
            {
                "username": admin.username,
                "role": admin.role,
                "permissions": list(granted),
            },
            operator,
        )
        return admin


class UpdateAdminUser:
    def __init__(self, admins: AdminRepository, audit: AuditRepository) -> None:
        self._admins = admins
        self._audit = audit

    def execute(
        self,
        admin_id: str,
        *,
        display_name: str,
        permissions: list[str] | tuple[str, ...] | None,
        is_active: bool,
        operator: str = "system",
        actor_admin_id: str = "",
        actor_permissions: Iterable[str] | None = None,
    ) -> Admin:
        target = self._admins.find_by_id(admin_id)
        if target is None:
            raise AdminUserNotFoundError()

        new_permissions = normalize_permissions(permissions)
        new_active = bool(is_active)

        _ensure_actor_can_manage(target, actor_permissions)
        _ensure_grant_within_actor(new_permissions, actor_permissions)

        if new_active and not new_permissions:
            raise AdminUserOperationError("启用状态的账号至少需要一个功能权限。")

        if actor_admin_id and target.admin_id == actor_admin_id:
            if not new_active:
                raise AdminUserOperationError(
                    "不能停用当前登录账号，请使用其他管理人员账号操作。"
                )
            if PERMISSION_USERS not in new_permissions:
                raise AdminUserOperationError(
                    "不能移除当前登录账号的用户管理权限，请使用其他管理人员账号操作。"
                )

        keeps_users = new_active and PERMISSION_USERS in new_permissions
        if target.is_active and PERMISSION_USERS in _effective_set(target) and not keeps_users:
            active_users_managers = _active_users_manager_count(self._admins)
            if active_users_managers is not None and active_users_managers <= 1:
                raise AdminLastAdminError()

        self._admins.update(
            admin_id=target.admin_id,
            display_name=(display_name or "").strip()[:64] or target.display_name,
            permissions=new_permissions,
            is_active=new_active,
        )
        updated = self._admins.find_by_id(target.admin_id) or target
        self._audit.append(
            "admin.user_updated",
            "admin",
            target.admin_id,
            {
                "username": target.username,
                "role": ROLE_MANAGER,
                "permissions": list(new_permissions),
                "is_active": new_active,
            },
            operator,
        )
        return updated


class ResetAdminUserPassword:
    def __init__(
        self,
        admins: AdminRepository,
        sessions: AdminSessionRepository,
        audit: AuditRepository,
    ) -> None:
        self._admins = admins
        self._sessions = sessions
        self._audit = audit

    def execute(
        self,
        admin_id: str,
        password: str,
        operator: str = "system",
        actor_permissions: Iterable[str] | None = None,
    ) -> None:
        target = self._admins.find_by_id(admin_id)
        if target is None:
            raise AdminUserNotFoundError()
        _ensure_actor_can_manage(target, actor_permissions)
        try:
            password_hash = hash_password(password)
        except ValueError as exc:
            raise AdminUserOperationError(str(exc)) from exc

        self._admins.update_password(target.admin_id, password_hash)
        self._sessions.revoke_all_for_admin(target.admin_id, datetime.now())
        self._audit.append(
            "admin.user_password_reset",
            "admin",
            target.admin_id,
            {"username": target.username},
            operator,
        )


class DeleteAdminUser:
    def __init__(
        self,
        admins: AdminRepository,
        sessions: AdminSessionRepository,
        audit: AuditRepository,
    ) -> None:
        self._admins = admins
        self._sessions = sessions
        self._audit = audit

    def execute(
        self,
        admin_id: str,
        operator: str = "system",
        actor_admin_id: str = "",
        actor_permissions: Iterable[str] | None = None,
    ) -> None:
        target = self._admins.find_by_id(admin_id)
        if target is None:
            raise AdminUserNotFoundError()
        _ensure_actor_can_manage(target, actor_permissions)
        if actor_admin_id and target.admin_id == actor_admin_id:
            raise AdminUserOperationError("不能删除当前登录账号。")
        if target.is_active and PERMISSION_USERS in _effective_set(target):
            active_users_managers = _active_users_manager_count(self._admins)
            if active_users_managers is not None and active_users_managers <= 1:
                raise AdminLastAdminError()

        self._sessions.revoke_all_for_admin(target.admin_id, datetime.now())
        self._admins.delete(target.admin_id)
        self._audit.append(
            "admin.user_deleted",
            "admin",
            target.admin_id,
            {"username": target.username},
            operator,
        )
