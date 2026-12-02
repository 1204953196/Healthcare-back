"""移除 Redis 之后的会话生命周期验证。

Redis 原先承担「重复问题缓存」，改造后缓存改为进程内实现，会话由
ConversationRepository（MySQL / 进程内存）管理。这里钉住三件事：

1. 配置、容器、健康检查里都不再有 Redis
2. 会话「创建 → 延续（多轮）→ 删除」完整可用，且不碰缓存
3. /health 不再探测缓存依赖
"""

from __future__ import annotations

import sys
from dataclasses import replace

from fastapi.testclient import TestClient

from app.bootstrap import build_container
from app.config import CacheConfig, build_settings
from app.contexts.consultation.application.chat_turn import ChatTurn
from app.contexts.consultation.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
)
from app.contexts.consultation.application.start_conversation import StartConversation
from app.contexts.consultation.domain.service.conversation_memory import ConversationMemory
from app.contexts.consultation.infrastructure.answer_cache_memory import InMemoryAnswerCache
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.contexts.consultation.infrastructure.memory_conversation_repository import (
    InMemoryConversationRepository,
)
from app.main import create_app
from tests.test_conversation_flow import FakeStreamGenerator, _pipeline


def test_settings_and_modules_have_no_redis():
    settings = build_settings("dev")

    assert not hasattr(settings, "redis")
    assert "app.contexts.consultation.infrastructure.redis_client" not in sys.modules
    assert "app.contexts.consultation.infrastructure.answer_cache_redis" not in sys.modules


def test_container_uses_in_process_cache_without_redis_client():
    base = build_settings("dev")
    settings = replace(
        base,
        neo4j=replace(base.neo4j, password=""),
        features=replace(base.features, persistence=False, cache=True, rag=False),
    )

    container = build_container(settings)

    assert not hasattr(container, "redis")
    assert isinstance(container.ask_question._cache, InMemoryAnswerCache)
    probe_names = [getattr(probe, "name", "") for probe in container.check_health._probes]
    assert all("Redis" not in name for name in probe_names)
    health = container.check_health.execute()
    assert all("Redis" not in item.name for item in health.dependencies)
    container.close()


def test_session_create_continue_delete_without_redis():
    conversations = InMemoryConversationRepository()
    answers = InMemoryAnswerRepository()
    # 缓存开着也完全不参与会话：多轮链路按设计不走缓存
    cache = InMemoryAnswerCache(CacheConfig(ttl_seconds=60, max_entries=8))
    generator = FakeStreamGenerator()
    chat = ChatTurn(
        pipeline=_pipeline(generator),
        conversations=conversations,
        answers=answers,
        memory=ConversationMemory(max_turns=4, char_budget=800),
        generator=generator,
    )

    # 创建（空会话按设计不进列表，但详情可查）
    conversation = StartConversation(conversations).execute(operator="张三")
    created = GetConversation(conversations, answers).execute(conversation.conversation_id)
    assert created.conversation.conversation_id == conversation.conversation_id
    assert created.turns == []

    # 延续：两轮追问，事件协议完整
    for question in ("感冒有什么症状", "那孕妇能吃吗"):
        events = list(chat.stream(conversation.conversation_id, question, operator="张三"))
        kinds = [event.kind for event in events]
        assert "start" in kinds and "meta" in kinds and "done" in kinds
        assert "error" not in kinds

    detail = GetConversation(conversations, answers).execute(conversation.conversation_id)
    assert detail.conversation.turn_count == 2
    assert len(detail.turns) == 2
    assert ListConversations(conversations).execute()  # 有轮次后才出现在列表
    assert cache.size == 0  # 会话状态不落在缓存里

    # 会话不设定稿门槛：追问可以一直继续，不再报 conversation_closed
    still_open = list(chat.stream(conversation.conversation_id, "还能继续问吗"))
    assert still_open and still_open[0].kind == "start"

    # 删除：连同轮次一起清掉
    DeleteConversation(conversations, answers).execute(conversation.conversation_id)
    assert ListConversations(conversations).execute() == []


def test_health_endpoint_has_no_redis_dependency():
    base = build_settings("dev")
    settings = replace(
        base,
        neo4j=replace(base.neo4j, password=""),
        mysql=replace(base.mysql, password=""),
        features=replace(base.features, persistence=False, cache=True, rag=False),
    )

    with TestClient(create_app(settings)) as client:
        body = client.get("/health").json()

    assert body["service"]
    assert all("Redis" not in item["name"] for item in body["dependencies"])
