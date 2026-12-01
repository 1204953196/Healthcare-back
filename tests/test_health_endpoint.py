"""接口层测试：/health 的响应形状。

故意不配数据库密码，验证「依赖没配好」时服务自身仍然活着，
并且把状态如实标成 down，而不是启动就崩。
"""

from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app.config import build_settings
from app.main import create_app


def _app_without_credentials():
    base = build_settings("dev")
    settings = replace(
        base,
        neo4j=replace(base.neo4j, password=""),
        mysql=replace(base.mysql, password=""),
        # 关掉文献检索：单测不该依赖本地索引文件，也不该去拉起 Milvus Lite
        features=replace(base.features, rag=False),
    )
    return create_app(settings)


def test_health_reports_down_when_graph_unconfigured():
    with TestClient(_app_without_credentials()) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()

    assert body["status"] == "down"
    assert body["service"]
    graph = next(item for item in body["dependencies"] if item["name"] == "知识图谱(Neo4j)")
    assert graph["healthy"] is False
    assert graph["detail"] == "未配置访问凭证"


def test_health_does_not_leak_internal_details():
    with TestClient(_app_without_credentials()) as client:
        body = client.get("/health").json()

    # 响应里不该出现驱动名、堆栈、主机端口等实现细节
    text = str(body)
    assert "Traceback" not in text
    assert "neo4j://" not in text
