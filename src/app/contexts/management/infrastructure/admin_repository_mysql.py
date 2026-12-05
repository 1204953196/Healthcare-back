"""管理人员账号与登录会话的 MySQL 实现。

约定：
- 用户名统一小写保存，登录时同样归一化；
- 会话表只存令牌的 SHA-256 摘要，明文令牌不落库；
- 查询活跃会话时直接 JOIN 账号表，禁用账号的旧令牌立即失效。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession
from app.contexts.management.domain.port.admin import AdminRepository, AdminSessionRepository
from app.contexts.management.domain.service.permissions import (
    LEGACY_ROLE_ADMIN,
    ROLE_MANAGER,
    effective_permissions,
)

_ADMIN_COLUMNS = (
    "admin_id, username, display_name, role, permissions_json, password_hash, is_active, "
    "created_at, updated_at, last_login_at"
)


def _permissions(row: dict) -> tuple[str, ...]:
    """JSON 列可能为空、也可能是历史脏数据，解析失败一律按空权限处理。"""
    raw = row.get("permissions_json")
    if not raw:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed)


def _to_admin(row: dict) -> Admin:
    return Admin(
        admin_id=row["admin_id"],
        username=row["username"],
        display_name=row["display_name"],
        role=row["role"],
        permissions=_permissions(row),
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

    @staticmethod
    def _filters(
        keyword: str = "", is_active: bool | None = None
    ) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        needle = (keyword or "").strip()
        if needle:
            like = f"%{needle}%"
            clauses.append(
                "(username LIKE %s OR display_name LIKE %s OR admin_id LIKE %s)"
            )
            params.extend([like, like, like])
        if is_active is not None:
            clauses.append("is_active = %s")
            params.append(1 if is_active else 0)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        return where, params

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

    def list(
        self,
        keyword: str = "",
        is_active: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Admin]:
        where, params = self._filters(keyword, is_active)
        params.extend([max(1, min(int(limit), 200)), max(0, int(offset))])
        rows = self._mysql.query(
            f"SELECT {_ADMIN_COLUMNS} FROM `{self.TABLE}` {where}"
            "ORDER BY created_at DESC, admin_id DESC LIMIT %s OFFSET %s",
            tuple(params),
        )
        return [_to_admin(row) for row in rows]

    def count(self, keyword: str = "", is_active: bool | None = None) -> int:
        where, params = self._filters(keyword, is_active)
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` {where}", tuple(params)
        )
        return int(row["total"]) if row else 0

    def count_active_with_permission(self, permission: str) -> int:
        """历史 admin 在迁移前隐含全部权限，统计时一并计入。"""
        row = self._mysql.query_one(
            f"SELECT COUNT(*) AS total FROM `{self.TABLE}` "
            "WHERE is_active = 1 AND (role = %s OR "
            "JSON_CONTAINS(COALESCE(permissions_json, JSON_ARRAY()), JSON_QUOTE(%s)))",
            (LEGACY_ROLE_ADMIN, permission),
        )
        return int(row["total"]) if row else 0

    def create(self, admin: Admin) -> None:
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` "
            "(`admin_id`, `username`, `display_name`, `role`, `permissions_json`, "
            "`password_hash`, `is_active`, `created_at`, `updated_at`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                admin.admin_id,
                admin.username,
                admin.display_name,
                admin.role,
                json.dumps(list(admin.permissions), ensure_ascii=False),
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

    def update(
        self,
        admin_id: str,
        display_name: str,
        permissions: tuple[str, ...],
        is_active: bool,
    ) -> None:
        self._mysql.execute(
            f"UPDATE `{self.TABLE}` SET display_name = %s, role = %s, "
            "permissions_json = %s, is_active = %s, updated_at = %s WHERE admin_id = %s",
            (
                display_name,
                ROLE_MANAGER,
                json.dumps(list(permissions), ensure_ascii=False),
                int(is_active),
                datetime.now(),
                admin_id,
            ),
        )

    def delete(self, admin_id: str) -> None:
        self._mysql.execute(
            f"DELETE FROM `{self.TABLE}` WHERE admin_id = %s", (admin_id,)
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
            f"SELECT a.admin_id, a.username, a.display_name, a.role, a.permissions_json "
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
            permissions=effective_permissions(row["role"], _permissions(row)),
            source="session",
            admin_id=row["admin_id"],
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
