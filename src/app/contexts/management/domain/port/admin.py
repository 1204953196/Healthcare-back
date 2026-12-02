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
