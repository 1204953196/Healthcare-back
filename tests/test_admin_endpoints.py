"""管理端全部 HTTP 接口的集成测试。

路由、鉴权、用例编排和状态机都跑真实代码；只把 MySQL / Neo4j / Milvus 换成假实现，
因此不需要外部服务，也不会改动真实知识库或索引。
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import build_settings
from app.contexts.consultation.application.check_health import HealthReport
from app.contexts.management.application.auth import (
    LoginAdmin,
    LogoutAdmin,
    ResolveAdminIdentity,
    hash_session_token,
)
from app.contexts.management.application.configs import ListConfigs, UpdateConfig
from app.contexts.management.application.documents import (
    DeleteDocument,
    ListDocuments,
    RebuildDocumentIndex,
    UploadDocument,
)
from app.contexts.management.application.knowledge import (
    ChangeKnowledgeStatus,
    DeleteKnowledge,
    ImportKnowledge,
    ListKnowledge,
    SaveKnowledge,
)
from app.contexts.management.application.operations import (
    ClearAnswerCache,
    ListAuditLogs,
    ViewRuntimeStatus,
)
from app.contexts.management.domain.model.admin import Admin, AdminIdentity, AdminSession
from app.contexts.management.domain.model.knowledge import STATUS_DRAFT, KnowledgeChange
from app.contexts.management.domain.service.password import hash_password
from app.main import create_app

TOKEN = "smoke-token"
HEADERS = {"X-Admin-Token": TOKEN}
IDENTITY = AdminIdentity("alice", "爱丽丝", "admin", source="session")


class FakeSessions:
    def __init__(self, identity: AdminIdentity) -> None:
        self.identity = identity
        self.sessions: set[str] = set()
        self.revoked: set[str] = set()
        self.created = 0

    def create(self, session: AdminSession) -> None:
        self.sessions.add(session.token_hash)
        self.created += 1

    def find_active(self, token_hash: str, now: datetime) -> AdminIdentity | None:
        if token_hash in self.revoked or token_hash not in self.sessions:
            return None
        return self.identity

    def revoke(self, token_hash: str, revoked_at: datetime) -> None:
        self.revoked.add(token_hash)

    def revoke_all_for_admin(self, admin_id: str, revoked_at: datetime) -> None:
        self.revoked.update(self.sessions)

    def delete_expired(self, now: datetime) -> int:
        return 0


class FakeAdmins:
    def __init__(self) -> None:
        self.admin = Admin(
            admin_id="admin-1",
            username="alice",
            display_name="爱丽丝",
            role="admin",
            password_hash=hash_password("Passw0rd!"),
            is_active=True,
        )

    def find_by_username(self, username: str) -> Admin | None:
        return self.admin if username == self.admin.username else None

    def find_by_id(self, admin_id: str) -> Admin | None:
        return self.admin if admin_id == self.admin.admin_id else None

    def touch_login(self, admin_id: str, logged_in_at: datetime) -> None:
        return None

    def update_password(self, admin_id: str, password_hash: str) -> None:
        return None


class FakeAudit:
    def __init__(self) -> None:
        self.actions: list[str] = []

    def append(self, action, target_type="", target_id="", detail=None, operator="admin") -> None:
        self.actions.append(action)

    def list(self, limit: int = 50, action: str = "") -> list[dict]:
        return [
            {
                "log_id": f"log-{index}",
                "operator": "alice",
                "action": item,
                "target_type": "knowledge",
                "target_id": "c1",
                "detail": "{}",
                "created_at": datetime.now(),
            }
            for index, item in enumerate(reversed(self.actions))
            if not action or item == action
        ][:limit]


class FakeChanges:
    def __init__(self) -> None:
        self.rows: dict[str, KnowledgeChange] = {}

    def list(self, status="", keyword="", limit=50) -> list[KnowledgeChange]:
        items = [item for item in self.rows.values() if not status or item.status == status]
        if keyword:
            items = [item for item in items if keyword in item.name or keyword in item.change_id]
        return sorted(items, key=lambda item: item.updated_at, reverse=True)[:limit]

    def get(self, change_id: str) -> KnowledgeChange | None:
        return self.rows.get(change_id)

    def save(self, change: KnowledgeChange) -> None:
        change.updated_at = datetime.now()
        self.rows[change.change_id] = change

    def delete(self, change_id: str) -> None:
        self.rows.pop(change_id, None)


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []
        self.unpublished: list[tuple[str, str]] = []

    def publish(self, label, name, properties, relations) -> None:
        self.published.append((label, name))

    def unpublish(self, label, name) -> None:
        self.unpublished.append((label, name))


class FakeDocuments:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.batch_calls = 0

    def list(self) -> list[dict]:
        return list(self.rows.values())

    def get(self, filename: str) -> dict | None:
        return self.rows.get(filename)

    def upsert(self, filename, size_bytes, chunks, index_version) -> None:
        self.rows[filename] = {
            "filename": filename,
            "size_bytes": size_bytes,
            "chunks": chunks,
            "index_version": index_version,
            "created_at": datetime.now(),
            "updated_at": datetime.now(),
        }

    def upsert_many(self, items: list[dict]) -> None:
        self.batch_calls += 1
        for item in items:
            self.upsert(**item)

    def delete(self, filename: str) -> None:
        self.rows.pop(filename, None)


class FakeIndexer:
    def __init__(self) -> None:
        self.rebuild_calls = 0

    def rebuild(self) -> dict:
        self.rebuild_calls += 1
        return {
            "version": "v-test",
            "chunks": 42,
            "documents": 2,
            "built_at": "2026-12-02T10:00:00",
        }

    def describe(self) -> dict:
        return {"version": "v-test", "chunks": 42, "schema": "hybrid"}


class FakeOverrides:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    def all(self) -> dict[str, str]:
        return dict(self.rows)

    def get(self, key: str) -> str | None:
        return self.rows.get(key)

    def set(self, key: str, value: str, operator: str) -> None:
        self.rows[key] = value


class FakeCheckHealth:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self) -> HealthReport:
        self.calls += 1
        return HealthReport("测试", "1", "test", "ok", [])


class FakeCacheAdmin:
    def clear(self) -> int:
        return 3

    def stats(self) -> dict:
        return {"enabled": True, "size": 0, "namespace": "ns"}


class Fixture:
    def __init__(self, tmp_path) -> None:
        self.tmp_path = tmp_path
        self.sessions = FakeSessions(IDENTITY)
        self.sessions.create(
            AdminSession(
                session_id="smoke",
                admin_id="admin-1",
                token_hash=hash_session_token(TOKEN),
                expires_at=datetime.now() + timedelta(hours=1),
                created_at=datetime.now(),
            )
        )
        self.audit = FakeAudit()
        self.changes = FakeChanges()
        self.publisher = FakePublisher()
        self.documents = FakeDocuments()
        self.indexer = FakeIndexer()
        self.overrides = FakeOverrides()
        self.health = FakeCheckHealth()
        self.cache_clears = 0
        self.admin = FakeAdmins()


@pytest.fixture
def admin_env(tmp_path, monkeypatch):
    import app.contexts.management.application.documents as documents_module

    monkeypatch.setattr(documents_module, "DOCS_DIR", tmp_path)
    base = build_settings()
    settings = replace(
        base,
        features=replace(base.features, persistence=True),
        mysql=replace(base.mysql, password="configured"),
    )
    app = create_app(settings)
    container = app.state.container
    fake = Fixture(tmp_path)

    container.mgmt_sessions = fake.sessions
    container.mgmt_resolve_identity = ResolveAdminIdentity(fake.sessions, True)
    container.mgmt_login = LoginAdmin(fake.admin, fake.sessions, fake.audit)
    container.mgmt_logout = LogoutAdmin(fake.sessions, fake.audit)

    save = SaveKnowledge(fake.changes, fake.audit)
    container.mgmt_list_knowledge = ListKnowledge(fake.changes)
    container.mgmt_save_knowledge = save
    container.mgmt_import_knowledge = ImportKnowledge(save)
    container.mgmt_change_status = ChangeKnowledgeStatus(
        fake.changes,
        fake.publisher,
        fake.audit,
        lambda: setattr(fake, "cache_clears", fake.cache_clears + 1),
    )
    container.mgmt_delete_knowledge = DeleteKnowledge(fake.changes, fake.audit)

    def on_rebuilt(version: str) -> None:
        fake.cache_clears += 1

    container.mgmt_list_documents = ListDocuments(fake.documents)
    container.mgmt_upload_document = UploadDocument(
        fake.documents, fake.indexer, fake.audit, on_rebuilt
    )
    container.mgmt_delete_document = DeleteDocument(
        fake.documents, fake.indexer, fake.audit, on_rebuilt
    )
    container.mgmt_rebuild_index = RebuildDocumentIndex(
        fake.documents, fake.indexer, fake.audit, on_rebuilt
    )

    container.mgmt_list_configs = ListConfigs(settings, fake.overrides)
    container.mgmt_update_config = UpdateConfig(fake.overrides, fake.audit)
    cache_admin = FakeCacheAdmin()
    container.mgmt_runtime_status = ViewRuntimeStatus(
        fake.health, fake.indexer, cache_admin
    )
    container.mgmt_clear_cache = ClearAnswerCache(
        cache_admin, fake.audit, on_cleared=container.mgmt_runtime_status.invalidate
    )
    container.mgmt_list_audit = ListAuditLogs(fake.audit)

    return TestClient(app), app, fake


def test_all_admin_routes_require_session(admin_env):
    client, _, _ = admin_env
    cases = [
        ("get", "/v1/admin/knowledge"),
        ("post", "/v1/admin/knowledge"),
        ("post", "/v1/admin/knowledge/import"),
        ("patch", "/v1/admin/knowledge/c1"),
        ("post", "/v1/admin/knowledge/c1/status"),
        ("delete", "/v1/admin/knowledge/c1"),
        ("get", "/v1/admin/documents"),
        ("post", "/v1/admin/documents"),
        ("delete", "/v1/admin/documents/a.pdf"),
        ("post", "/v1/admin/documents/rebuild-index"),
        ("get", "/v1/admin/configs"),
        ("patch", "/v1/admin/configs/RAG_TOP_K"),
        ("get", "/v1/admin/runtime/status"),
        ("post", "/v1/admin/runtime/cache/clear"),
        ("get", "/v1/admin/runtime/audit-logs"),
        ("get", "/v1/admin/auth/me"),
        ("post", "/v1/admin/auth/logout"),
    ]
    for method, path in cases:
        response = getattr(client, method)(path)
        assert response.status_code == 401, (method, path, response.text)


def test_login_me_and_logout(admin_env):
    client, _, fake = admin_env
    response = client.post(
        "/v1/admin/auth/login", json={"username": "alice", "password": "Passw0rd!"}
    )
    assert response.status_code == 200
    assert response.json()["token"]
    assert client.get("/v1/admin/auth/me", headers=HEADERS).json()["username"] == "alice"
    assert client.post("/v1/admin/auth/logout", headers=HEADERS).status_code == 204
    assert client.get("/v1/admin/auth/me", headers=HEADERS).status_code == 401
    assert fake.audit.actions[-1] == "admin.logout"


def test_management_storage_guard_returns_503():
    base = build_settings()
    settings = replace(base, features=replace(base.features, persistence=False))
    app = create_app(settings)
    client = TestClient(app)
    for path in ("/v1/admin/knowledge", "/v1/admin/documents", "/v1/admin/configs"):
        assert client.get(path, headers=HEADERS).status_code == 503


def test_knowledge_full_flow(admin_env):
    client, _, fake = admin_env
    payload = {
        "label": "Disease",
        "name": "感冒",
        "properties": {"desc": "常见呼吸道问题"},
        "relations": [{"type": "has_symptom", "target_label": "Symptom", "target_name": "咳嗽"}],
    }
    created = client.post("/v1/admin/knowledge", json=payload, headers=HEADERS)
    assert created.status_code == 201
    change_id = created.json()["change_id"]
    assert created.json()["status"] == "draft"

    updated = client.patch(
        f"/v1/admin/knowledge/{change_id}",
        json={**payload, "name": "普通感冒"},
        headers=HEADERS,
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "普通感冒"

    listed = client.get(
        "/v1/admin/knowledge?status=draft&keyword=感冒&limit=10", headers=HEADERS
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    imported = client.post(
        "/v1/admin/knowledge/import",
        json={"items": [payload, {**payload, "label": "Unknown", "name": "坏数据"}]},
        headers=HEADERS,
    )
    assert imported.status_code == 201
    assert imported.json()["total"] == 2
    assert imported.json()["created"] == 1
    assert imported.json()["failed"] == 1

    for action, status in [
        ("submit", "pending_review"),
        ("approve", "approved"),
        ("publish", "published"),
        ("unpublish", "draft"),
    ]:
        response = client.post(
            f"/v1/admin/knowledge/{change_id}/status",
            json={"action": action, "note": "test"},
            headers=HEADERS,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == status

    assert fake.publisher.published == [("Disease", "普通感冒")]
    assert fake.publisher.unpublished == [("Disease", "普通感冒")]
    assert fake.cache_clears == 2

    assert client.delete(f"/v1/admin/knowledge/{change_id}", headers=HEADERS).status_code == 204
    assert change_id not in fake.changes.rows


def test_knowledge_rejects_invalid_payload_and_transition(admin_env):
    client, _, _ = admin_env
    bad = client.post(
        "/v1/admin/knowledge",
        json={"label": "Unknown", "name": "x", "properties": {}, "relations": []},
        headers=HEADERS,
    )
    assert bad.status_code == 400

    created = client.post(
        "/v1/admin/knowledge",
        json={"label": "Disease", "name": "测试", "properties": {}, "relations": []},
        headers=HEADERS,
    )
    response = client.post(
        f"/v1/admin/knowledge/{created.json()['change_id']}/status",
        json={"action": "publish"},
        headers=HEADERS,
    )
    assert response.status_code == 409


def test_documents_full_flow(admin_env):
    client, _, fake = admin_env
    (fake.tmp_path / "a.pdf").write_bytes(b"%PDF-1.4 a")
    (fake.tmp_path / "b.pdf").write_bytes(b"%PDF-1.4 b")

    listed = client.get("/v1/admin/documents", headers=HEADERS)
    assert listed.status_code == 200
    assert listed.json()["total"] == 0

    uploaded = client.post(
        "/v1/admin/documents",
        files={"file": ("new.pdf", b"%PDF-1.4 new", "application/pdf")},
        headers=HEADERS,
    )
    assert uploaded.status_code == 201
    assert uploaded.json()["version"] == "v-test"
    assert "new.pdf" in fake.documents.rows

    rejected = client.post(
        "/v1/admin/documents",
        files={"file": ("bad.txt", b"plain", "text/plain")},
        headers=HEADERS,
    )
    assert rejected.status_code == 400

    rebuilt = client.post("/v1/admin/documents/rebuild-index", headers=HEADERS)
    assert rebuilt.status_code == 200
    assert rebuilt.json()["chunks"] == 42
    assert fake.documents.batch_calls == 1

    deleted = client.delete("/v1/admin/documents/a.pdf", headers=HEADERS)
    assert deleted.status_code == 204
    assert "a.pdf" not in fake.documents.rows
    assert fake.indexer.rebuild_calls == 3


def test_document_upload_rolls_back_on_index_failure(admin_env):
    client, _, fake = admin_env
    fake.indexer.rebuild = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    response = client.post(
        "/v1/admin/documents",
        files={"file": ("new.pdf", b"%PDF-1.4 new", "application/pdf")},
        headers=HEADERS,
    )
    assert response.status_code == 503
    assert not (fake.tmp_path / "new.pdf").exists()


def test_configs_mask_and_whitelist(admin_env):
    client, _, fake = admin_env
    listed = client.get("/v1/admin/configs", headers=HEADERS)
    assert listed.status_code == 200
    items = {item["key"]: item for item in listed.json()["items"]}
    assert items["DEEPSEEK_API_KEY"]["sensitive"] is True
    assert items["RAG_TOP_K"]["editable"] is True

    response = client.patch("/v1/admin/configs/RAG_TOP_K", json={"value": "6"}, headers=HEADERS)
    assert response.status_code == 200
    assert fake.overrides.rows["RAG_TOP_K"] == "6"

    forbidden = client.patch(
        "/v1/admin/configs/NEO4J_PASSWORD", json={"value": "x"}, headers=HEADERS
    )
    assert forbidden.status_code == 400


def test_runtime_status_cache_and_audit(admin_env):
    client, _, fake = admin_env
    status = client.get("/v1/admin/runtime/status", headers=HEADERS)
    assert status.status_code == 200
    assert status.json()["health"]["status"] == "ok"
    assert status.json()["index"]["version"] == "v-test"

    second = client.get("/v1/admin/runtime/status", headers=HEADERS)
    assert second.status_code == 200
    # 未做 TTL 缓存时每次都会重新探活；缓存后两次请求只探一次
    assert fake.health.calls == 1

    cleared = client.post("/v1/admin/runtime/cache/clear", headers=HEADERS)
    assert cleared.status_code == 200
    assert cleared.json()["cleared"] == 3

    # 清缓存必须让运行总览的 TTL 缓存失效，否则紧接着刷新仍显示旧条数
    third = client.get("/v1/admin/runtime/status", headers=HEADERS)
    assert third.status_code == 200
    assert fake.health.calls == 2

    logs = client.get("/v1/admin/runtime/audit-logs?action=cache.clear", headers=HEADERS)
    assert logs.status_code == 200
    assert logs.json()["items"][0]["action"] == "cache.clear"
