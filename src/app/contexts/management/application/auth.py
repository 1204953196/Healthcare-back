"""管理人员登录、会话解析与账号维护用例。"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession
from app.contexts.management.domain.port.admin import AdminRepository, AdminSessionRepository
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.service.password import (
    hash_password,
    normalize_username,
    validate_password,
    validate_username,
    verify_password,
)
from app.contexts.management.domain.service.permissions import (
    ROLE_MANAGER,
    effective_permissions,
    normalize_permissions,
)
from app.shared.errors import (
    AdminAccountExistsError,
    AdminAuthError,
    AdminLoginFailedError,
    AdminNotConfiguredError,
)

DEFAULT_SESSION_TTL_SECONDS = 12 * 60 * 60

# 用户名不存在时也做一次等量哈希，避免通过响应时间枚举账号。
_DUMMY_PASSWORD_HASH = hash_password("UnusedAccount!2026")


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LoginResult:
    token: str
    expires_at: datetime
    identity: AdminIdentity


class LoginAdmin:
    """校验账号密码并签发可撤销的服务端会话。"""

    def __init__(
        self,
        admins: AdminRepository,
        sessions: AdminSessionRepository,
        audit: AuditRepository,
        ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        self._admins = admins
        self._sessions = sessions
        self._audit = audit
        self._ttl = max(1, ttl_seconds)

    def execute(self, username: str, password: str) -> LoginResult:
        name = normalize_username(username)
        admin = self._admins.find_by_username(name) if name else None

        if admin is None or not admin.is_active:
            verify_password(password, _DUMMY_PASSWORD_HASH)
            self._record_failure(name)
            raise AdminLoginFailedError()
        if not verify_password(password, admin.password_hash):
            self._record_failure(name)
            raise AdminLoginFailedError()

        now = datetime.now()
        token = secrets.token_urlsafe(32)
        session = AdminSession(
            session_id=uuid.uuid4().hex,
            admin_id=admin.admin_id,
            token_hash=hash_session_token(token),
            expires_at=now + timedelta(seconds=self._ttl),
            created_at=now,
        )
        self._sessions.delete_expired(now)
        self._sessions.create(session)
        self._admins.touch_login(admin.admin_id, now)

        identity = AdminIdentity(
            username=admin.username,
            display_name=admin.display_name,
            role=admin.role,
            permissions=effective_permissions(admin.role, admin.permissions),
            source="session",
            admin_id=admin.admin_id,
        )
        self._audit.append(
            "admin.login", "admin", admin.admin_id, {"username": admin.username}, admin.username
        )
        return LoginResult(token=token, expires_at=session.expires_at, identity=identity)

    def _record_failure(self, username: str) -> None:
        self._audit.append(
            "admin.login_failed",
            "admin",
            username[:64] or "unknown",
            {"result": "invalid_credentials"},
            username[:64] or "unknown",
        )


class LogoutAdmin:
    """只撤销当前令牌，不影响该账号的其他登录。"""

    def __init__(self, sessions: AdminSessionRepository, audit: AuditRepository) -> None:
        self._sessions = sessions
        self._audit = audit

    def execute(self, token: str, operator: str = "admin") -> None:
        if not token:
            return
        self._sessions.revoke(hash_session_token(token), datetime.now())
        self._audit.append("admin.logout", "admin", operator, {}, operator)


class ResolveAdminIdentity:
    """只按账号登录会话解析身份；没有可用的账号体系时拒绝管理端访问。"""

    def __init__(self, sessions: AdminSessionRepository, storage_available: bool) -> None:
        self._sessions = sessions
        self._storage_available = storage_available

    def execute(self, token: str | None) -> AdminIdentity:
        if not self._storage_available:
            raise AdminNotConfiguredError()
        if not token:
            raise AdminAuthError()

        identity = self._sessions.find_active(hash_session_token(token), datetime.now())
        if identity is None:
            raise AdminAuthError()
        return identity


class CreateAdmin:
    """命令行创建管理人员账号。"""

    def __init__(self, admins: AdminRepository, audit: AuditRepository) -> None:
        self._admins = admins
        self._audit = audit

    def execute(
        self,
        username: str,
        password: str,
        display_name: str = "",
        permissions: tuple[str, ...] | list[str] | None = None,
    ) -> Admin:
        name = validate_username(username)
        password_hash = hash_password(password)
        if self._admins.find_by_username(name) is not None:
            raise AdminAccountExistsError()

        granted = normalize_permissions(permissions)
        if not granted:
            raise ValueError("至少需要为用户分配一个功能权限。")

        now = datetime.now()
        admin = Admin(
            admin_id=uuid.uuid4().hex,
            username=name,
            display_name=display_name.strip() or name,
            role=ROLE_MANAGER,
            permissions=granted,
            password_hash=password_hash,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self._admins.create(admin)
        self._audit.append(
            "admin.account_created", "admin", admin.admin_id, {"username": name}, "system"
        )
        return admin


class ResetAdminPassword:
    """重置已有管理人员密码，并撤销其全部登录会话。"""

    def __init__(
        self,
        admins: AdminRepository,
        sessions: AdminSessionRepository,
        audit: AuditRepository,
    ) -> None:
        self._admins = admins
        self._sessions = sessions
        self._audit = audit

    def execute(self, username: str, password: str) -> Admin:
        name = validate_username(username)
        password_hash = hash_password(password)
        admin = self._admins.find_by_username(name)
        if admin is None:
            raise AdminLoginFailedError()
        self._admins.update_password(admin.admin_id, password_hash)
        self._sessions.revoke_all_for_admin(admin.admin_id, datetime.now())
        self._audit.append(
            "admin.password_reset", "admin", admin.admin_id, {"username": name}, "system"
        )
        return Admin(
            admin_id=admin.admin_id,
            username=admin.username,
            display_name=admin.display_name,
            role=admin.role,
            permissions=admin.permissions,
            password_hash=password_hash,
            is_active=admin.is_active,
            created_at=admin.created_at,
            updated_at=datetime.now(),
            last_login_at=admin.last_login_at,
        )
