"""管理人员账号与登录会话仓储端口。"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession


class AdminRepository(Protocol):
    def find_by_username(self, username: str) -> Admin | None:
        ...

    def find_by_id(self, admin_id: str) -> Admin | None:
        ...

    def create(self, admin: Admin) -> None:
        ...

    def update_password(self, admin_id: str, password_hash: str) -> None:
        ...

    def touch_login(self, admin_id: str, logged_in_at: datetime) -> None:
        ...

    # 用户管理：列表分页 / 关键词模糊查询 / 功能权限维护
    def list(
        self,
        keyword: str = "",
        is_active: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Admin]:
        ...

    def count(
        self,
        keyword: str = "",
        is_active: bool | None = None,
    ) -> int:
        ...

    def count_active_with_permission(self, permission: str) -> int:
        """启用且拥有指定功能权限的账号数（含历史 admin 的全量语义）。"""
        ...

    def update(
        self,
        admin_id: str,
        display_name: str,
        permissions: tuple[str, ...],
        is_active: bool,
    ) -> None:
        ...

    def delete(self, admin_id: str) -> None:
        ...


class AdminSessionRepository(Protocol):
    def create(self, session: AdminSession) -> None:
        ...

    def find_active(self, token_hash: str, now: datetime) -> AdminIdentity | None:
        ...

    def revoke(self, token_hash: str, revoked_at: datetime) -> None:
        ...

    def revoke_all_for_admin(self, admin_id: str, revoked_at: datetime) -> None:
        ...

    def delete_expired(self, now: datetime) -> int:
        ...
