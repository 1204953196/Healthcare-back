"""管理人员账号与登录会话的 MySQL 实现。

约定：
- 用户名统一小写保存，登录时同样归一化；
- 会话表只存令牌的 SHA-256 摘要，明文令牌不落库；
- 查询活跃会话时直接 JOIN 账号表，禁用账号的旧令牌立即失效。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession
from app.contexts.management.domain.port.admin import AdminRepository, AdminSessionRepository

_ADMIN_COLUMNS = (
    "admin_id, username, display_name, role, password_hash, is_active, "
    "created_at, updated_at, last_login_at"
)


def _to_admin(row: dict) -> Admin:
    return Admin(
        admin_id=row["admin_id"],
        username=row["username"],
        display_name=row["display_name"],
        role=row["role"],
        password_hash=row["password_hash"],
        is_active=bool(row["is_active"]),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
        last_login_at=row.get("last_login_at"),
    )


class MySQLAdminRepository(AdminRepository):
    TABLE = "management_admins"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def find_by_username(self, username: str) -> Admin | None:
        row = self._mysql.query_one(
            f"SELECT {_ADMIN_COLUMNS} FROM `{self.TABLE}` WHERE username = %s LIMIT 1",
            (username,),
        )
        return _to_admin(row) if row else None

    def find_by_id(self, admin_id: str) -> Admin | None:
        row = self._mysql.query_one(
            f"SELECT {_ADMIN_COLUMNS} FROM `{self.TABLE}` WHERE admin_id = %s LIMIT 1",
            (admin_id,),
        )
        return _to_admin(row) if row else None

    def create(self, admin: Admin) -> None:
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(`admin_id`, `username`, `display_name`, `role`, `password_hash`, "
            "`is_active`, `created_at`, `updated_at`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                admin.admin_id,
                admin.username,
                admin.display_name,
                admin.role,
                admin.password_hash,
                int(admin.is_active),
                admin.created_at or datetime.now(),
                admin.updated_at or datetime.now(),
            ),
        )

    def update_password(self, admin_id: str, password_hash: str) -> None:
        self._mysql.execute(
            f"UPDATE `{self.TABLE}` SET password_hash = %s, updated_at = %s WHERE admin_id = %s",
            (password_hash, datetime.now(), admin_id),
        )

    def touch_login(self, admin_id: str, logged_in_at: datetime) -> None:
        self._mysql.execute(
            f"UPDATE `{self.TABLE}` SET last_login_at = %s WHERE admin_id = %s",
            (logged_in_at, admin_id),
        )


class MySQLAdminSessionRepository(AdminSessionRepository):
    TABLE = "management_admin_sessions"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def create(self, session: AdminSession) -> None:
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(`session_id`, `admin_id`, `token_hash`, `expires_at`, `created_at`) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                session.session_id or uuid.uuid4().hex,
                session.admin_id,
                session.token_hash,
                session.expires_at,
                session.created_at,
            ),
        )

    def find_active(self, token_hash: str, now: datetime) -> AdminIdentity | None:
        row = self._mysql.query_one(
            f"SELECT a.username, a.display_name, a.role "
            f"FROM `{self.TABLE}` s "
            f"JOIN `{MySQLAdminRepository.TABLE}` a ON a.admin_id = s.admin_id "
            "WHERE s.token_hash = %s AND s.revoked_at IS NULL "
            "AND s.expires_at > %s AND a.is_active = 1 LIMIT 1",
            (token_hash, now),
        )
        if not row:
            return None
        return AdminIdentity(
            username=row["username"],
            display_name=row["display_name"],
            role=row["role"],
            source="session",
        )

    def revoke(self, token_hash: str, revoked_at: datetime) -> None:
        self._mysql.execute(
            f"UPDATE `{self.TABLE}` SET revoked_at = %s "
            "WHERE token_hash = %s AND revoked_at IS NULL",
            (revoked_at, token_hash),
        )

    def revoke_all_for_admin(self, admin_id: str, revoked_at: datetime) -> None:
        self._mysql.execute(
            f"UPDATE `{self.TABLE}` SET revoked_at = %s "
            "WHERE admin_id = %s AND revoked_at IS NULL",
            (revoked_at, admin_id),
        )

    def delete_expired(self, now: datetime) -> int:
        return int(
            self._mysql.execute(
                f"DELETE FROM `{self.TABLE}` WHERE expires_at < %s", (now,)
            )
        )
