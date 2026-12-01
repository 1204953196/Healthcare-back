"""接口测试：历史与审核路由。

用桩容器替换真实依赖，验证「路由 → 用例 → 响应」这条线是通的，
包括错误码是否按约定翻译（404 / 409）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import build_settings
from app.contexts.consultation.application.get_answer import GetAnswer
from app.contexts.consultation.application.list_answers import ListAnswers
from app.contexts.consultation.application.review_answer import ReviewAnswer
from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus, Reliability
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.main import create_app


@pytest.fixture
def client():
    repository = InMemoryAnswerRepository()
    repository.save(
        Answer(
            answer_id="a-1",
            question="感冒有什么症状",
            content="头痛、鼻塞。",
            status=AnswerStatus.ANSWERED,
            reliability=Reliability.SUPPORTED,
            operator="张三",
            created_at=datetime(2026, 12, 1, 20, 0, 0),
        )
    )

    base = build_settings("dev")
    settings = replace(
        base,
        neo4j=replace(base.neo4j, password=""),
        mysql=replace(base.mysql, password=""),
        features=replace(base.features, rag=False),
    )
    app = create_app(settings)
    # 只替换用例依赖，路由本身保持真实注册
    app.state.container = SimpleNamespace(
        list_answers=ListAnswers(repository),
        get_answer=GetAnswer(repository),
        review_answer=ReviewAnswer(repository),
    )

    with TestClient(app) as test_client:
        yield test_client


def test_list_records(client):
    response = client.get("/v1/qa/records")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["answer_id"] == "a-1"


def test_get_record(client):
    response = client.get("/v1/qa/records/a-1")

    assert response.status_code == 200
    assert response.json()["question"] == "感冒有什么症状"


def test_get_missing_record_returns_404_with_human_message(client):
    response = client.get("/v1/qa/records/nope")

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "answer_not_found"
    assert "没有找到" in body["message"]


def test_approve_record(client):
    response = client.post(
        "/v1/qa/records/a-1/review",
        json={"action": "approve", "reviewer": "李医生", "content": "建议多休息。"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["review_status"] == "approved"
    assert body["final_reply"] == "建议多休息。"


def test_review_twice_returns_409(client):
    payload = {"action": "approve", "reviewer": "李医生", "content": "已确认"}
    client.post("/v1/qa/records/a-1/review", json=payload)

    response = client.post("/v1/qa/records/a-1/review", json=payload)

    assert response.status_code == 409
    assert response.json()["code"] == "review_conflict"


def test_invalid_action_is_rejected_by_validation(client):
    response = client.post("/v1/qa/records/a-1/review", json={"action": "maybe", "reviewer": "李医生"})

    assert response.status_code == 422
    assert response.json()["code"] == "invalid_request"
