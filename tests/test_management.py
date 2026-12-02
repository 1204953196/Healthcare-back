"""管理端纯领域测试：不连 MySQL / Neo4j / Milvus。"""
from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.config import build_settings
from app.contexts.management.application.knowledge import ImportKnowledge, SaveKnowledge
from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.domain.model.knowledge import KnowledgeChange, Relation
from app.contexts.management.domain.service.config_guard import is_allowed, mask, normalize
from app.contexts.management.domain.service.knowledge_validator import validate_payload
from app.contexts.management.domain.service.review_flow import next_status
from app.contexts.management.infrastructure.neo4j_knowledge_publisher import (
    Neo4jKnowledgePublisher,
)


def test_review_flow_happy_path():
    assert next_status("draft", "submit") == "pending_review"
    assert next_status("pending_review", "approve") == "approved"
    assert next_status("approved", "publish") == "published"
    assert next_status("published", "unpublish") == "draft"


def test_review_flow_reject_and_resubmit():
    assert next_status("pending_review", "reject") == "rejected"
    assert next_status("rejected", "submit") == "pending_review"


@pytest.mark.parametrize(
    "current, action",
    [("draft", "approve"), ("approved", "reject"), ("published", "publish"), ("draft", "publish")],
)
def test_review_flow_forbids_illegal_actions(current, action):
    with pytest.raises(ValueError):
        next_status(current, action)


def test_knowledge_validator_accepts_known_relations():
    label, name, props, relations = validate_payload(
        "Disease",
        " 感冒 ",
        {"desc": "常见呼吸道问题"},
        [{"type": "has_symptom", "target_label": "Symptom", "target_name": "咳嗽"}],
    )
    assert label == "Disease"
    assert name == "感冒"
    assert props == {"desc": "常见呼吸道问题"}
    assert relations == [Relation("has_symptom", "Symptom", "咳嗽")]


@pytest.mark.parametrize(
    "label, name, props, relations",
    [
        ("Unknown", "x", {}, []),
        ("Disease", "x", {"not_allowed": "y"}, []),
        ("Disease", "x", {}, [{"type": "DROP", "target_label": "Drug", "target_name": "y"}]),
        ("Disease", "x; MATCH (n) DELETE n", {}, []),
    ],
)
def test_knowledge_validator_rejects_unknown_or_injected_values(label, name, props, relations):
    with pytest.raises(ValueError):
        validate_payload(label, name, props, relations)


def test_config_guard_masks_sensitive_values_but_not_others():
    assert mask("NEO4J_PASSWORD", "abcdefgh") == "ab********"
    assert mask("RAG_TOP_K", "4") == "4"
    assert is_allowed("RAG_TOP_K") is True
    assert is_allowed("NEO4J_PASSWORD") is False


def test_config_guard_normalizes_values():
    assert normalize("RAG_ALWAYS_RETRIEVE", "false") == "false"
    assert normalize("CACHE_TTL_SECONDS", "120") == "120"
    with pytest.raises(ValueError):
        normalize("RAG_MIN_SCORE", "1.5")


class FakeClient:
    def __init__(self):
        self.calls = []

    def execute(self, cypher, params=None):
        self.calls.append((cypher, params))
        return 1


def test_publisher_uses_allowlisted_identifiers_and_parameters():
    client = FakeClient()
    publisher = Neo4jKnowledgePublisher(client)
    publisher.publish(
        "Disease",
        "感冒",
        {"desc": "描述"},
        [Relation("has_symptom", "Symptom", "咳嗽")],
    )
    assert len(client.calls) == 3
    assert "MERGE (n:Disease {name: $name})" in client.calls[0][0]
    assert client.calls[0][1]["name"] == "感冒"
    assert "WHERE type(r) IN $types DELETE r" in client.calls[1][0]
    assert "MERGE (a)-[:has_symptom]->(b)" in client.calls[2][0]
    assert client.calls[2][1]["target_name"] == "咳嗽"


def _client_with_account_login(account_login: bool) -> TestClient:
    from app.main import create_app

    base = build_settings()
    settings = replace(
        base,
        features=replace(base.features, persistence=account_login),
        mysql=replace(base.mysql, password="configured" if account_login else ""),
    )
    return TestClient(create_app(settings))


def test_admin_auth_requires_account_session():
    assert _client_with_account_login(False).get("/v1/admin/auth/me").status_code == 503
    client = _client_with_account_login(True)
    assert client.get("/v1/admin/auth/me").status_code == 401


class FakeChanges:
    def __init__(self) -> None:
        self.saved: list[KnowledgeChange] = []

    def save(self, change: KnowledgeChange) -> None:
        self.saved.append(change)


class FakeAudit:
    def __init__(self) -> None:
        self.actions: list[str] = []

    def append(self, action, target_type="", target_id="", detail=None, operator="admin") -> None:
        self.actions.append(action)


def test_import_knowledge_keeps_going_after_invalid_row():
    save = SaveKnowledge(FakeChanges(), FakeAudit())
    created, errors = ImportKnowledge(save).execute(
        [
            {"label": "Disease", "name": "感冒", "properties": {"desc": "常见呼吸道问题"}, "relations": []},
            {"label": "Unknown", "name": "坏数据", "properties": {}, "relations": []},
            {"label": "Drug", "name": "阿莫西林", "properties": {"desc": "抗生素"}, "relations": []},
        ],
        operator="alice",
    )

    assert [change.name for change in created] == ["感冒", "阿莫西林"]
    assert len(errors) == 1
    assert errors[0]["row"] == 2
    assert errors[0]["name"] == "坏数据"
    assert "user_message" not in errors[0]
    assert all(change.created_by == "alice" for change in created)


def test_import_endpoint_returns_created_items_and_row_errors():
    client = _client_with_account_login(True)
    app = client.app
    app.state.container.mgmt_resolve_identity = type(
        "FakeResolver", (), {"execute": lambda self, token: AdminIdentity("alice", "爱丽丝", "admin")}
    )()
    app.state.container.mgmt_import_knowledge = type(
        "FakeImport",
        (),
        {
            "execute": lambda self, items, operator="admin": (
                [KnowledgeChange(change_id="new-1", label="Disease", name="感冒")],
                [{"row": 2, "name": "坏数据", "message": "知识内容格式不正确"}],
            )
        },
    )()

    response = client.post(
        "/v1/admin/knowledge/import",
        json={"items": [{"label": "Disease", "name": "感冒"}, {"label": "Unknown", "name": "坏数据"}]},
        headers={"X-Admin-Token": "any"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["total"] == 2
    assert body["created"] == 1
    assert body["failed"] == 1
    assert body["items"][0]["change_id"] == "new-1"
    assert body["errors"][0]["row"] == 2
