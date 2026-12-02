"""管理端真实环境冒烟测试（需先启动服务）。

默认跳过。运行方式：

    $env:HEALTHCARE_E2E = "1"
    python -m pytest tests/e2e_admin_live.py -q -s

只做可逆操作：临时管理员、草稿变更单、配置改回原值；不发布知识、不改文献索引。
测试结束会清理临时账号、会话、审计、变更单和配置覆盖。
"""
from __future__ import annotations

import os
import time
import uuid

import httpx
import pytest

from app.config import build_settings
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.application.auth import CreateAdmin
from app.contexts.management.infrastructure.admin_repository_mysql import MySQLAdminRepository
from app.contexts.management.infrastructure.audit_repository_mysql import MySQLAuditRepository

BASE = os.getenv("ADMIN_E2E_BASE", "http://127.0.0.1:8000")
TIMINGS: list[tuple[str, str, float]] = []


@pytest.mark.skipif(os.getenv("HEALTHCARE_E2E") != "1", reason="需要设置 HEALTHCARE_E2E=1 并启动服务")
def test_admin_live_smoke():
    settings = build_settings()
    if not settings.features.persistence or not settings.mysql.configured:
        pytest.skip("需要开启持久化并配置 MySQL")
    if not _reachable():
        pytest.skip(f"{BASE} 上没有运行中的后端服务")

    username = "e2e_" + uuid.uuid4().hex[:8]
    password = "Smoke#2026!"
    mysql = MySQLClient(settings.mysql)
    admins = MySQLAdminRepository(mysql)
    audit = MySQLAuditRepository(mysql)
    admin = CreateAdmin(admins, audit).execute(username, password, "E2E 冒烟测试")
    admin_id = admin.admin_id
    created_changes: list[str] = []

    def call(method: str, path: str, token: str = "", **kwargs):
        headers = dict(kwargs.pop("headers", {}))
        if token:
            headers["X-Admin-Token"] = token
        started = time.perf_counter()
        response = httpx.request(
            method, f"{BASE}{path}", headers=headers, timeout=30, **kwargs
        )
        TIMINGS.append((method, path, (time.perf_counter() - started) * 1000))
        return response

    try:
        assert call("GET", "/v1/admin/knowledge").status_code == 401

        bad = call(
            "POST",
            "/v1/admin/auth/login",
            json={"username": username, "password": "wrong"},
        )
        assert bad.status_code == 401

        login = call(
            "POST",
            "/v1/admin/auth/login",
            json={"username": username, "password": password},
        )
        assert login.status_code == 200, login.text
        token = login.json()["token"]
        assert call("GET", "/v1/admin/auth/me", token).status_code == 200

        for path in (
            "/v1/admin/knowledge",
            "/v1/admin/knowledge?status=draft&keyword=无此条目&limit=10",
            "/v1/admin/documents",
            "/v1/admin/configs",
            "/v1/admin/runtime/status",
            "/v1/admin/runtime/status",  # 第二次应命中探活缓存
            "/v1/admin/runtime/audit-logs?limit=10",
        ):
            response = call("GET", path, token)
            assert response.status_code == 200, (path, response.text)

        payload = {
            "label": "Disease",
            "name": f"E2E测试-{uuid.uuid4().hex[:6]}",
            "properties": {"desc": "自动化测试草稿，测试后删除"},
            "relations": [],
        }
        created = call("POST", "/v1/admin/knowledge", token, json=payload)
        assert created.status_code == 201, created.text
        change_id = created.json()["change_id"]
        created_changes.append(change_id)

        updated = call(
            "PATCH", f"/v1/admin/knowledge/{change_id}", token, json={**payload, "name": payload["name"] + "-改"}
        )
        assert updated.status_code == 200, updated.text

        for action in ("submit", "reject"):
            response = call(
                "POST", f"/v1/admin/knowledge/{change_id}/status", token, json={"action": action}
            )
            assert response.status_code == 200, (action, response.text)

        assert call("DELETE", f"/v1/admin/knowledge/{change_id}", token).status_code == 204
        created_changes.clear()

        imported = call(
            "POST",
            "/v1/admin/knowledge/import",
            token,
            json={"items": [payload, {**payload, "label": "Unknown", "name": "坏数据"}]},
        )
        assert imported.status_code == 201, imported.text
        assert imported.json()["created"] == 1
        assert imported.json()["failed"] == 1
        created_changes.extend(item["change_id"] for item in imported.json()["items"])

        current_ttl = str(settings.cache.ttl_seconds)
        config = call(
            "PATCH", "/v1/admin/configs/CACHE_TTL_SECONDS", token, json={"value": current_ttl}
        )
        assert config.status_code == 200, config.text

        cleared = call("POST", "/v1/admin/runtime/cache/clear", token)
        assert cleared.status_code == 200, cleared.text

        assert call("POST", "/v1/admin/auth/logout", token).status_code == 204
        assert call("GET", "/v1/admin/auth/me", token).status_code == 401
    finally:
        for change_id in created_changes:
            mysql.execute(
                "DELETE FROM management_knowledge_changes WHERE change_id = %s", (change_id,)
            )
        mysql.execute("DELETE FROM management_admin_sessions WHERE admin_id = %s", (admin_id,))
        mysql.execute("DELETE FROM management_audit_logs WHERE operator = %s OR target_id = %s", (username, admin_id))
        mysql.execute("DELETE FROM management_config_overrides WHERE updated_by = %s", (username,))
        mysql.execute("DELETE FROM management_admins WHERE admin_id = %s", (admin_id,))
        mysql.close()

    print("\n管理端接口耗时（毫秒）：")
    for method, path, elapsed in TIMINGS:
        print(f"  {elapsed:8.1f}  {method:6} {path}")


def _reachable() -> bool:
    try:
        httpx.get(f"{BASE}/health", timeout=3)
        return True
    except httpx.HTTPError:
        return False
