"""依赖装配。

说白了就是一个手写的小容器：读配置 → 造客户端 → 造用例 → 塞进 app.state。
不用 DI 框架，因为对象图还很浅，手写反而一眼看得清谁依赖谁。

RAG 五件套在这里被拼起来，顺序就是数据流的方向：

    RetrieverPort ─┐
                   ├─→ RagPipeline ─→ AskQuestion ─→ HTTP
    KnowledgePort ─┘        ↑
    QueryPlanner / ContextAssembler / GroundingChecker / Generator

开关在这里起作用：
    persistence=false → 用内存仓储（重启即丢，但问答照跑、会话照建）
    cache=false       → 不构造缓存对象，用例里填空即可
    rag=false         → 不构造检索器，管道退化为「图谱 + 模板/模型」——
                        能答，但不再是 RAG（这一项等于关掉了知识库）

会话管理不经过缓存：ConversationRepository（MySQL / 进程内存）负责
创建、延续、删除；原来的 Redis 客户端、Redis 缓存与 Redis 探针已移除。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings
from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.application.check_health import CheckHealth
from app.contexts.consultation.application.rag_pipeline import RagPipeline
from app.contexts.consultation.application.chat_turn import ChatTurn
from app.contexts.consultation.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
    RenameConversation,
)
from app.contexts.consultation.application.start_conversation import StartConversation
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.cache import AnswerCache
from app.contexts.consultation.domain.port.conversation_repository import ConversationRepository
from app.contexts.consultation.domain.port.generator import AnswerGeneratorPort
from app.contexts.consultation.domain.port.retriever import RetrieverPort
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.context_assembler import (
    ContextAssembler,
    ContextBudget,
)
from app.contexts.consultation.domain.service.conversation_memory import ConversationMemory
from app.contexts.consultation.domain.service.grounding import GroundingChecker
from app.contexts.consultation.domain.service.query_planner import QueryPlanner
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import ComplexityJudge
from app.contexts.consultation.infrastructure.answer_cache_memory import InMemoryAnswerCache
from app.contexts.consultation.infrastructure.answer_repository_mysql import MySQLAnswerRepository
from app.contexts.consultation.infrastructure.conversation_repository_mysql import (
    MySQLConversationRepository,
)
from app.contexts.consultation.infrastructure.deepseek_generator import DeepSeekGenerator
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.contexts.consultation.infrastructure.memory_conversation_repository import (
    InMemoryConversationRepository,
)
from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient
from app.contexts.consultation.infrastructure.neo4j_dictionary import Neo4jEntityDictionary
from app.contexts.consultation.infrastructure.neo4j_knowledge import Neo4jKnowledge
from app.contexts.consultation.infrastructure.probes import (
    MySQLProbe,
    Neo4jProbe,
    SchemaProbe,
)
from app.contexts.management.application.auth import (
    LoginAdmin,
    LogoutAdmin,
    ResolveAdminIdentity,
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
from app.contexts.management.infrastructure.admin_repository_mysql import (
    MySQLAdminRepository,
    MySQLAdminSessionRepository,
)
from app.contexts.management.infrastructure.audit_repository_mysql import MySQLAuditRepository
from app.contexts.management.infrastructure.cache_admin_adapter import CacheAdminAdapter
from app.contexts.management.infrastructure.config_repository_mysql import (
    MySQLConfigOverrideRepository,
)
from app.contexts.management.infrastructure.document_index_service import DocumentIndexService
from app.contexts.management.infrastructure.document_repository_mysql import (
    MySQLDocumentRepository,
)
from app.contexts.management.infrastructure.knowledge_change_repository_mysql import (
    MySQLKnowledgeChangeRepository,
)
from app.contexts.management.infrastructure.management_neo4j_client import (
    ManagementNeo4jClient,
)
from app.contexts.management.infrastructure.neo4j_knowledge_publisher import (
    Neo4jKnowledgePublisher,
)


@dataclass
class Container:
    """本次进程内共享的实例集合。"""

    settings: Settings
    neo4j: Neo4jClient
    mysql: MySQLClient
    check_health: CheckHealth
    ask_question: AskQuestion
    # 多轮助手
    start_conversation: StartConversation
    list_conversations: ListConversations
    get_conversation: GetConversation
    rename_conversation: RenameConversation
    delete_conversation: DeleteConversation
    chat_turn: ChatTurn
    # 管理端账号登录：所有管理接口统一解析账号会话
    mgmt_login: LoginAdmin
    mgmt_logout: LogoutAdmin
    mgmt_resolve_identity: ResolveAdminIdentity
    retriever: RetrieverPort | None = None
    cache_namespace: str = ""
    # 管理端：与咨询侧共用 MySQL / Neo4j 连接配置，写能力独立成适配器
    management_neo4j: ManagementNeo4jClient | None = None
    mgmt_list_knowledge: ListKnowledge | None = None
    mgmt_save_knowledge: SaveKnowledge | None = None
    mgmt_import_knowledge: ImportKnowledge | None = None
    mgmt_change_status: ChangeKnowledgeStatus | None = None
    mgmt_delete_knowledge: DeleteKnowledge | None = None
    mgmt_list_documents: ListDocuments | None = None
    mgmt_upload_document: UploadDocument | None = None
    mgmt_delete_document: DeleteDocument | None = None
    mgmt_rebuild_index: RebuildDocumentIndex | None = None
    mgmt_list_configs: ListConfigs | None = None
    mgmt_update_config: UpdateConfig | None = None
    mgmt_runtime_status: ViewRuntimeStatus | None = None
    mgmt_clear_cache: ClearAnswerCache | None = None
    mgmt_list_audit: ListAuditLogs | None = None

    def close(self) -> None:
        self.neo4j.close()
        if self.management_neo4j is not None:
            self.management_neo4j.close()
        self.mysql.close()


def build_container(settings: Settings) -> Container:
    neo4j = Neo4jClient(settings.neo4j)
    mysql = MySQLClient(settings.mysql)

    # ---- 领域能力 ----
    knowledge = Neo4jKnowledge(neo4j, settings.neo4j)
    dictionary = Neo4jEntityDictionary(neo4j)
    classifier = QuestionClassifier(dictionary)
    composer = AnswerComposer()

    # ---- 可替换的实现：跟随开关 ----
    repository: AnswerRepository = (
        MySQLAnswerRepository(mysql) if settings.features.persistence else InMemoryAnswerRepository()
    )
    # 会话和轮次用同一套开关：没开持久化就都在内存里，重启即丢，但功能完整
    conversations: ConversationRepository = (
        MySQLConversationRepository(mysql)
        if settings.features.persistence
        else InMemoryConversationRepository()
    )
    # 重复问题缓存改为进程内实现：不连任何外部服务，也不承载会话状态。
    # 会话的创建 / 延续 / 删除全部走下面的 conversations 仓储。
    cache: AnswerCache | None = (
        InMemoryAnswerCache(settings.cache) if settings.features.cache else None
    )

    # 检索要加载向量模型，只在开启时才构造（模型本身仍是懒加载，启动不卡）
    retriever: RetrieverPort | None = None
    if settings.features.rag:
        retriever = MilvusRetriever(settings.rag, EmbeddingModel(settings.rag.embedding_model))

    # 没配密钥就不接生成——此时回答由模板组织，功能不受影响
    generator: AnswerGeneratorPort | None = None
    if settings.llm.configured:
        generator = DeepSeekGenerator(settings.llm)

    pipeline = RagPipeline(
        classifier=classifier,
        knowledge=knowledge,
        composer=composer,
        retriever=retriever,
        generator=generator,
        planner=QueryPlanner(),
        assembler=ContextAssembler(
            ContextBudget(
                char_budget=settings.rag.context_char_budget,
                chunk_chars=settings.rag.context_chunk_chars,
                max_chunks_per_doc=settings.rag.max_chunks_per_doc,
                max_literature_items=settings.rag.top_k,
            )
        ),
        grounder=GroundingChecker(),
        complexity=ComplexityJudge(),
        top_k=settings.rag.top_k,
        min_score=settings.rag.min_score,
        mixed_min_score=settings.rag.mixed_min_score,
        mixed_literature_limit=settings.rag.mixed_limit,
        always_retrieve=settings.rag.always_retrieve,
    )

    # 缓存命名空间 = 索引版本 + 提示词版本 + 模型。
    # 三者任一变化，缓存整体失效一次——宁可穿透，不可返回旧知识。
    # 管理端重建索引后会用同一个函数算出新命名空间并刷新问答用例。
    def make_cache_namespace(index_version: str) -> str:
        return ":".join(
            [
                index_version or "noindex",
                getattr(generator, "prompt_version", "template"),
                settings.llm.model,
            ]
        )

    cache_namespace = make_cache_namespace(
        retriever.index_version if retriever else "noindex"
    )
    namespace_holder = {"value": cache_namespace}

    ask_question = AskQuestion(
        pipeline=pipeline,
        repository=repository,
        cache=cache,
        cache_namespace=cache_namespace,
    )

    # 多轮助手：会话仓储 + 记忆窗口 + 流式编排。
    # ChatTurn 单独持有 generator，是因为流式需要拿到它的 stream()，
    # 而 RagPipeline 只负责「准备依据」和「收尾校验」两段。
    chat_turn = ChatTurn(
        pipeline=pipeline,
        conversations=conversations,
        answers=repository,
        memory=ConversationMemory(
            max_turns=settings.chat.history_turns,
            char_budget=settings.chat.history_char_budget,
        ),
        generator=generator,
    )

    # 只探「真的会用到」的依赖。没开启持久化就去探 MySQL，只会制造假告警。
    probes = [Neo4jProbe(neo4j)]
    required = {"知识图谱(Neo4j)"}  # 图谱仍是硬依赖：它是结构化事实的唯一来源
    if settings.features.persistence:
        probes.append(MySQLProbe(mysql))
        # 连得上不代表表建好了。缺表会让列表/落库直接 500，所以算硬依赖。
        probes.append(SchemaProbe(mysql))
        required.add("表结构(MySQL)")
    # 进程内缓存不需要探活；Redis 探针已随 Redis 依赖一并移除
    if retriever is not None:
        probes.append(retriever)  # 它自带 check()，本身就是个探针

    check_health = CheckHealth(
        probes,
        service=settings.app.name,
        version=settings.app.version,
        env=settings.env,
        required=required,
    )

    # ------------------------------------------------------------------ 管理端
    # 写图谱用独立客户端：consultation 的 Neo4jClient 仍然只有只读方法。
    management_neo4j = ManagementNeo4jClient(settings.neo4j)
    publisher = Neo4jKnowledgePublisher(management_neo4j)
    changes = MySQLKnowledgeChangeRepository(mysql)
    documents = MySQLDocumentRepository(mysql)
    config_overrides = MySQLConfigOverrideRepository(mysql)
    audit = MySQLAuditRepository(mysql)
    admins = MySQLAdminRepository(mysql)
    admin_sessions = MySQLAdminSessionRepository(mysql)
    account_login_available = settings.features.persistence and mysql.configured
    indexer = DocumentIndexService(settings.rag, retriever if isinstance(retriever, MilvusRetriever) else None)

    def clear_cache() -> None:
        # 缓存是增强能力：清不动也不能阻断管理操作（12.4）
        if cache is not None:
            cache.clear()

    runtime_status = ViewRuntimeStatus(
        check_health,
        indexer,
        CacheAdminAdapter(cache, lambda: namespace_holder["value"]),
        settings.management.runtime_status_ttl_seconds,
    )

    def on_index_rebuilt(version: str) -> None:
        namespace_holder["value"] = make_cache_namespace(version)
        ask_question.refresh_cache_namespace(namespace_holder["value"])
        clear_cache()
        runtime_status.invalidate()

    cache_admin = CacheAdminAdapter(cache, lambda: namespace_holder["value"])
    save_knowledge = SaveKnowledge(changes, audit)

    return Container(
        settings=settings,
        neo4j=neo4j,
        mysql=mysql,
        check_health=check_health,
        ask_question=ask_question,
        start_conversation=StartConversation(conversations),
        list_conversations=ListConversations(conversations),
        get_conversation=GetConversation(conversations, repository),
        rename_conversation=RenameConversation(conversations),
        delete_conversation=DeleteConversation(conversations, repository),
        chat_turn=chat_turn,
        mgmt_login=LoginAdmin(
            admins, admin_sessions, audit, settings.management.session_ttl_seconds
        ),
        mgmt_logout=LogoutAdmin(admin_sessions, audit),
        mgmt_resolve_identity=ResolveAdminIdentity(admin_sessions, account_login_available),
        retriever=retriever,
        cache_namespace=cache_namespace,
        management_neo4j=management_neo4j,
        mgmt_list_knowledge=ListKnowledge(changes),
        mgmt_save_knowledge=save_knowledge,
        mgmt_import_knowledge=ImportKnowledge(save_knowledge),
        mgmt_change_status=ChangeKnowledgeStatus(changes, publisher, audit, clear_cache),
        mgmt_delete_knowledge=DeleteKnowledge(changes, audit),
        mgmt_list_documents=ListDocuments(documents),
        mgmt_upload_document=UploadDocument(documents, indexer, audit, on_index_rebuilt),
        mgmt_delete_document=DeleteDocument(documents, indexer, audit, on_index_rebuilt),
        mgmt_rebuild_index=RebuildDocumentIndex(documents, indexer, audit, on_index_rebuilt),
        mgmt_list_configs=ListConfigs(settings, config_overrides),
        mgmt_update_config=UpdateConfig(config_overrides, audit),
        mgmt_runtime_status=runtime_status,
        mgmt_clear_cache=ClearAnswerCache(cache_admin, audit),
        mgmt_list_audit=ListAuditLogs(audit),
    )
