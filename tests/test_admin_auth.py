"""管理人员登录域测试：不连 MySQL / Neo4j。"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import build_settings
from app.contexts.management.application.auth import (
    LoginAdmin,
    LoginResult,
    LogoutAdmin,
    ResetAdminPassword,
    ResolveAdminIdentity,
    hash_session_token,
)
from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession
from app.contexts.management.domain.service.password import (
    hash_password,
    validate_password,
    validate_username,
    verify_password,
)
from app.shared.errors import AdminAuthError, AdminLoginFailedError, AdminNotConfiguredError


class FakeAdmins:
    def __init__(self, admin: Admin) -> None:
        self.admin = admin

    def find_by_username(self, username: str) -> Admin | None:
        return self.admin if self.admin.username == username else None

    def find_by_id(self, admin_id: str) -> Admin | None:
        return self.admin if self.admin.admin_id == admin_id else None

    def create(self, admin: Admin) -> None:
        self.admin = admin

    def update_password(self, admin_id: str, password_hash: str) -> None:
        self.admin = replace(self.admin, password_hash=password_hash)

    def touch_login(self, admin_id: str, logged_in_at: datetime) -> None:
        self.admin = replace(self.admin, last_login_at=logged_in_at)


class FakeSessions:
    def __init__(self, identity: AdminIdentity) -> None:
        self.identity = identity
        self.sessions: dict[str, AdminSession] = {}
        self.revoked: set[str] = set()

    def create(self, session: AdminSession) -> None:
        self.sessions[session.token_hash] = session

    def find_active(self, token_hash: str, now: datetime) -> AdminIdentity | None:
        session = self.sessions.get(token_hash)
        if session is None or token_hash in self.revoked or session.expires_at <= now:
            return None
        return self.identity

    def revoke(self, token_hash: str, revoked_at: datetime) -> None:
        self.revoked.add(token_hash)

    def revoke_all_for_admin(self, admin_id: str, revoked_at: datetime) -> None:
        self.revoked.update(
            token_hash
            for token_hash, session in self.sessions.items()
            if session.admin_id == admin_id
        )

    def delete_expired(self, now: datetime) -> int:
        expired = [key for key, item in self.sessions.items() if item.expires_at < now]
        for key in expired:
            self.sessions.pop(key, None)
        return len(expired)


class FakeAudit:
    def __init__(self) -> None:
        self.actions: list[str] = []

    def append(self, action, target_type="", target_id="", detail=None, operator="admin") -> None:
        self.actions.append(action)


def _admin() -> Admin:
    return Admin(
        admin_id="admin-1",
        username="alice",
        display_name="爱丽丝",
        role="admin",
        password_hash=hash_password("Passw0rd!"),
        is_active=True,
    )


def _login_parts(admin: Admin | None = None):
    admin = admin or _admin()
    identity = AdminIdentity(admin.username, admin.display_name, admin.role)
    return FakeAdmins(admin), FakeSessions(identity), FakeAudit()


def test_password_hash_round_trip_and_validation():
    encoded = hash_password("Passw0rd!")
    assert verify_password("Passw0rd!", encoded) is True
    assert verify_password("passw0rd!", encoded) is False
    assert verify_password("Passw0rd!", "broken$hash") is False
    with pytest.raises(ValueError):
        validate_password("alllowercase")
    with pytest.raises(ValueError):
        validate_username("a!")


def test_login_creates_revocable_session_and_audit():
    admins, sessions, audit = _login_parts()
    result = LoginAdmin(admins, sessions, audit, ttl_seconds=3600).execute(
        " ALICE ", "Passw0rd!"
    )

    assert result.identity.username == "alice"
    assert result.identity.display_name == "爱丽丝"
    assert result.expires_at > datetime.now()
    assert hash_session_token(result.token) in sessions.sessions
    assert audit.actions == ["admin.login"]
    assert admins.admin.last_login_at is not None


def test_login_rejects_wrong_password_and_audits_failure():
    admins, sessions, audit = _login_parts()
    with pytest.raises(AdminLoginFailedError):
        LoginAdmin(admins, sessions, audit).execute("alice", "WrongPassw0rd!")
    assert sessions.sessions == {}
    assert audit.actions == ["admin.login_failed"]


def test_resolve_identity_supports_session_and_logout():
    admins, sessions, audit = _login_parts()
    result = LoginAdmin(admins, sessions, audit).execute("alice", "Passw0rd!")
    resolver = ResolveAdminIdentity(sessions, True)

    assert resolver.execute(result.token).username == "alice"
    with pytest.raises(AdminAuthError):
        resolver.execute("unknown")

    LogoutAdmin(sessions, audit).execute(result.token, "alice")
    with pytest.raises(AdminAuthError):
        resolver.execute(result.token)


def test_identity_resolution_requires_account_storage():
    _, sessions, _ = _login_parts()
    resolver = ResolveAdminIdentity(sessions, False)
    with pytest.raises(AdminNotConfiguredError):
        resolver.execute(None)
    with pytest.raises(AdminNotConfiguredError):
        resolver.execute("any-token")


def test_reset_password_revokes_existing_sessions():
    admins, sessions, audit = _login_parts()
    login = LoginAdmin(admins, sessions, audit)
    result = login.execute("alice", "Passw0rd!")

    ResetAdminPassword(admins, sessions, audit).execute("alice", "NewPassw0rd!")
    assert verify_password("NewPassw0rd!", admins.admin.password_hash) is True
    with pytest.raises(AdminAuthError):
        ResolveAdminIdentity(sessions, True).execute(result.token)


def test_expired_session_is_rejected():
    admin = _admin()
    identity = AdminIdentity(admin.username, admin.display_name, admin.role)
    sessions = FakeSessions(identity)
    sessions.create(
        AdminSession(
            session_id="old",
            admin_id=admin.admin_id,
            token_hash=hash_session_token("expired-token"),
            expires_at=datetime.now() - timedelta(seconds=1),
            created_at=datetime.now() - timedelta(hours=2),
        )
    )
    with pytest.raises(AdminAuthError):
        ResolveAdminIdentity(sessions, True).execute("expired-token")


def test_login_endpoint_returns_session_token_and_profile():
    from app.main import create_app

    base = build_settings()
    settings = replace(
        base,
        features=replace(base.features, persistence=True),
        mysql=replace(base.mysql, password="configured"),
    )
    app = create_app(settings)

    class FakeLogin:
        def execute(self, username: str, password: str) -> LoginResult:
            identity = AdminIdentity("alice", "爱丽丝", "admin")
            return LoginResult("issued-token", datetime.now() + timedelta(hours=1), identity)

    app.state.container.mgmt_login = FakeLogin()
    response = TestClient(app).post(
        "/v1/admin/auth/login", json={"username": "alice", "password": "Passw0rd!"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["token"] == "issued-token"
    assert body["profile"]["username"] == "alice"
    assert body["profile"]["display_name"] == "爱丽丝"
