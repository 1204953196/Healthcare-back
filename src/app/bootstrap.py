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

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from app.config import Settings
from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.application.answer_evidence import ExpandAnswerEvidence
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
from app.contexts.consultation.domain.port.knowledge import KnowledgeGraphPort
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
from app.contexts.consultation.infrastructure.failover_repositories import (
    FailoverAnswerRepository,
    FailoverConversationRepository,
)
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.contexts.consultation.infrastructure.memory_conversation_repository import (
    InMemoryConversationRepository,
)
from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient
from app.contexts.consultation.infrastructure.neo4j_dictionary import Neo4jEntityDictionary
from app.contexts.consultation.infrastructure.neo4j_graph_recall import Neo4jGraphRecall
from app.contexts.consultation.infrastructure.neo4j_knowledge import Neo4jKnowledge
from app.contexts.consultation.infrastructure.probes import (
    LLMProbe,
    MySQLProbe,
    Neo4jProbe,
    SchemaProbe,
)
from app.contexts.management.application.answers import GetAnswer, ListAnswers
from app.contexts.management.application.auth import (
    LoginAdmin,
    LogoutAdmin,
    ResolveAdminIdentity,
)
from app.contexts.management.application.configs import ListConfigs, UpdateConfig
from app.contexts.management.domain.model.ontology import get_default_registry
from app.contexts.management.domain.service.config_guard import (
    SETTINGS_ATTRS,
    coerce_value,
    is_allowed,
    is_index_rebuild_required,
    normalize,
)
from app.contexts.management.application.documents import (
    DeleteDocument,
    ListDocumentChunks,
    ListDocuments,
    QueryDocuments,
    RebuildDocumentIndex,
    UploadDocument,
)
from app.contexts.management.application.graph import (
    DeleteGraphNode,
    DeleteGraphRelation,
    ListGraphRelationTypes,
    ViewGraph,
    ViewGraphNodes,
    ViewGraphRelations,
)
from app.contexts.management.application.nodes import (
    ChangeNodeStatus,
    DeleteNode,
    ImportNodes,
    ListNodes,
    SaveNode,
)
from app.contexts.management.application.ontology import (
    ListOntologyLabels,
    RegisterOntologyLabel,
)
from app.contexts.management.application.relations import (
    ChangeRelationStatus,
    DeleteRelation,
    ImportRelations,
    ListRelations,
    SaveRelation,
)
from app.contexts.management.application.operations import (
    ClearAnswerCache,
    ListAuditLogs,
    ListRuntimeLogs,
    ResetModelCircuit,
    ViewRuntimeStatus,
)
from app.contexts.management.application.users import (
    CreateAdminUser,
    DeleteAdminUser,
    ListAdminUsers,
    ResetAdminUserPassword,
    UpdateAdminUser,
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
from app.contexts.management.infrastructure.management_neo4j_client import (
    ManagementNeo4jClient,
)
from app.contexts.management.infrastructure.mysql_node_change_repository import (
    MySQLNodeChangeRepository,
)
from app.contexts.management.infrastructure.mysql_relation_change_repository import (
    MySQLRelationChangeRepository,
)
from app.contexts.management.infrastructure.neo4j_graph_editor import Neo4jGraphEditor
from app.contexts.management.infrastructure.neo4j_graph_reader import Neo4jGraphReader
from app.contexts.management.infrastructure.neo4j_node_lookup import Neo4jNodeLookup
from app.contexts.management.infrastructure.neo4j_node_publisher import Neo4jNodePublisher
from app.contexts.management.infrastructure.neo4j_relation_publisher import (
    Neo4jRelationPublisher,
)
from app.shared.ratelimit import SlidingWindowLimiter

logger = logging.getLogger(__name__)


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
    # 「查看更多」：按回答落库的意图重放图谱查询，分页取回被截断的依据
    answers: AnswerRepository
    knowledge: KnowledgeGraphPort
    expand_answer_evidence: ExpandAnswerEvidence
    # 管理端账号登录：所有管理接口统一解析账号会话
    mgmt_login: LoginAdmin
    mgmt_logout: LogoutAdmin
    mgmt_resolve_identity: ResolveAdminIdentity
    # 用户管理：新增 / 授权 / 启停 / 重置密码 / 删除
    mgmt_list_admins: ListAdminUsers | None = None
    mgmt_create_admin_user: CreateAdminUser | None = None
    mgmt_update_admin_user: UpdateAdminUser | None = None
    mgmt_reset_admin_password: ResetAdminUserPassword | None = None
    mgmt_delete_admin_user: DeleteAdminUser | None = None
    retriever: RetrieverPort | None = None
    cache_namespace: str = ""
    # 管理端：与咨询侧共用 MySQL / Neo4j 连接配置，写能力独立成适配器
    management_neo4j: ManagementNeo4jClient | None = None
    # 图谱实况：只读浏览 Neo4j 当前节点与关系
    mgmt_view_graph: ViewGraph | None = None
    mgmt_view_graph_nodes: ViewGraphNodes | None = None
    mgmt_view_graph_relations: ViewGraphRelations | None = None
    mgmt_list_graph_relation_types: ListGraphRelationTypes | None = None
    # 图谱维护：直接删除节点 / 关系
    mgmt_graph_editor: Neo4jGraphEditor | None = None
    mgmt_delete_graph_node: DeleteGraphNode | None = None
    mgmt_delete_graph_relation: DeleteGraphRelation | None = None
    # 节点管理子模块
    mgmt_list_nodes: ListNodes | None = None
    mgmt_save_node: SaveNode | None = None
    mgmt_import_nodes: ImportNodes | None = None
    mgmt_change_node_status: ChangeNodeStatus | None = None
    mgmt_delete_node: DeleteNode | None = None
    # 本体注册表（TC-074）：查看 / 注册知识类型
    ontology: object | None = None
    mgmt_list_ontology_labels: ListOntologyLabels | None = None
    mgmt_register_ontology_label: RegisterOntologyLabel | None = None
    # 关系管理子模块（只通过 NodeLookup 依赖节点模块）
    mgmt_node_lookup: Neo4jNodeLookup | None = None
    mgmt_list_relations: ListRelations | None = None
    mgmt_save_relation: SaveRelation | None = None
    mgmt_import_relations: ImportRelations | None = None
    mgmt_change_relation_status: ChangeRelationStatus | None = None
    mgmt_delete_relation: DeleteRelation | None = None
    mgmt_list_documents: ListDocuments | None = None
    mgmt_query_documents: QueryDocuments | None = None
    mgmt_list_document_chunks: ListDocumentChunks | None = None
    mgmt_upload_document: UploadDocument | None = None
    mgmt_delete_document: DeleteDocument | None = None
    mgmt_rebuild_index: RebuildDocumentIndex | None = None
    mgmt_list_configs: ListConfigs | None = None
    mgmt_update_config: UpdateConfig | None = None
    mgmt_runtime_status: ViewRuntimeStatus | None = None
    mgmt_reset_model: ResetModelCircuit | None = None
    mgmt_clear_cache: ClearAnswerCache | None = None
    mgmt_list_logs: ListRuntimeLogs | None = None
    mgmt_list_answers: ListAnswers | None = None
    mgmt_get_answer: GetAnswer | None = None
    mgmt_list_audit: ListAuditLogs | None = None
    # 预热动作：把「第一次用到才加载」的重活挪到启动后后台跑一遍
    warmup: Callable[[], None] | None = None
    # 访问控制限流器（TC-069）
    consult_limiter: SlidingWindowLimiter | None = None
    login_limiter: SlidingWindowLimiter | None = None

    def start_warmup(self) -> bool:
        """后台预热，不阻塞启动。

        这些依赖都是懒加载的：向量模型 7 秒、jieba 分词器 1 秒、索引装载近 1 秒。
        懒加载对「启动速度」友好，对「第一个用户」极不友好——实测进程刚起来时
        第一个问题要等 10~18 秒。放到启动后的后台线程里跑，第一个问题就只等
        正常的几百毫秒。

        失败不影响服务：预热只是提前做同一件事，真实请求里还会再试一次。
        """
        if self.warmup is None:
            return False

        def run() -> None:
            try:
                self.warmup()  # type: ignore[misc]
            except Exception:
                logger.warning("启动预热失败，首个问题会稍慢（不影响作答）", exc_info=True)

        threading.Thread(target=run, name="warmup", daemon=True).start()
        return True

    def close(self) -> None:
        self.neo4j.close()
        if self.management_neo4j is not None:
            self.management_neo4j.close()
        self.mysql.close()


def build_container(settings: Settings) -> Container:
    neo4j = Neo4jClient(settings.neo4j)
    mysql = MySQLClient(settings.mysql)
    config_overrides = MySQLConfigOverrideRepository(mysql)

    # ---- 领域能力 ----
    knowledge = Neo4jKnowledge(neo4j, settings.neo4j)
    # 本体注册表：内置类型 + 后台注册的扩展类型。词典据此多加载自定义实体名，
    # 节点校验据此判断标签是否合法（TC-074）。
    ontology = get_default_registry()
    dictionary = Neo4jEntityDictionary(neo4j, ontology.custom_labels())
    classifier = QuestionClassifier(dictionary)
    composer = AnswerComposer()

    # 第二路召回：与向量召回并行。图谱不可用时它自己返回空结果，不影响主链路
    graph_recall = (
        Neo4jGraphRecall(
            neo4j,
            dictionary,
            settings.rag,
            source=f"知识图谱/{settings.neo4j.database}",
        )
        if settings.rag.graph_recall_enabled
        else None
    )

    # ---- 可替换的实现：跟随开关 ----
    # 开持久化时套一层降级包装：MySQL 停掉后仍能建会话、继续多轮问答（TC-048），
    # 健康检查把这时的状态报成 degraded，而不是让主链路直接不可用。
    if settings.features.persistence:
        repository: AnswerRepository = FailoverAnswerRepository(MySQLAnswerRepository(mysql))
        conversations: ConversationRepository = FailoverConversationRepository(
            MySQLConversationRepository(mysql)
        )
    else:
        repository = InMemoryAnswerRepository()
        conversations = InMemoryConversationRepository()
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

    assembler = ContextAssembler(
        ContextBudget(
            char_budget=settings.rag.context_char_budget,
            chunk_chars=settings.rag.context_chunk_chars,
            max_chunks_per_doc=settings.rag.max_chunks_per_doc,
            max_literature_items=settings.rag.top_k,
        )
    )
    pipeline = RagPipeline(
        classifier=classifier,
        knowledge=knowledge,
        composer=composer,
        retriever=retriever,
        generator=generator,
        graph_recall=graph_recall,
        planner=QueryPlanner(),
        assembler=assembler,
        grounder=GroundingChecker(),
        complexity=ComplexityJudge(),
        top_k=settings.rag.top_k,
        min_score=settings.rag.min_score,
        mixed_min_score=settings.rag.mixed_min_score,
        mixed_literature_limit=settings.rag.mixed_limit,
        always_retrieve=settings.rag.always_retrieve,
        graph_supplement_limit=settings.rag.graph_recall_supplement_limit,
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
    memory = ConversationMemory(
        max_turns=settings.chat.history_turns,
        char_budget=settings.chat.history_char_budget,
    )
    chat_turn = ChatTurn(
        pipeline=pipeline,
        conversations=conversations,
        answers=repository,
        memory=memory,
        generator=generator,
    )
    # 访问控制：咨询侧按 IP 限流；管理端登录按失败次数限流（TC-069）。
    # 限流器挂在容器上，测试可清零，管理端运行总览也能读到它们的配置。
    consult_limiter = SlidingWindowLimiter(
        limit=settings.security.consult_rate_limit_per_minute, window_seconds=60
    )
    login_limiter = SlidingWindowLimiter(
        limit=settings.security.login_max_failures,
        window_seconds=settings.security.login_window_seconds,
    )

    # 缓存运维：单轮答案缓存 + 多轮链路的短期复用缓存一起清（TC-050）。
    cache_admin = CacheAdminAdapter(
        cache, lambda: namespace_holder["value"], extra_layers=[chat_turn]
    )

    # 只探「真的会用到」的依赖。没开启持久化就去探 MySQL，只会制造假告警。
    #
    # 只有知识图谱是硬依赖：没有它，结构化事实就没了，问答主链路无法工作。
    # MySQL / 表结构 / 文献库 / 模型 / 缓存都只是增强能力，任何一项故障都应
    # 报 degraded 而不是 down——否则运维会在大盘上看到一个「挂了」但问答仍
    # 正常工作的服务，告警和实际可用性对不上。
    probes = [Neo4jProbe(neo4j)]
    required = {"知识图谱(Neo4j)"}
    if settings.features.persistence:
        probes.append(MySQLProbe(mysql))
        # 连得上不代表表建好了。缺表会让列表/落库失败，但问答本身仍可作答，
        # 因此只降级，不把整个服务判成 down。
        probes.append(SchemaProbe(mysql))
    if cache is not None and callable(getattr(cache, "check", None)):
        probes.append(cache)
    if retriever is not None:
        probes.append(retriever)  # 它自带 check()，本身就是个探针
    if generator is not None:
        probes.append(LLMProbe(generator))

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
    graph_reader = Neo4jGraphReader(
        neo4j,
        relation_types_ttl_seconds=settings.management.list_cache_ttl_seconds,
        registry=ontology,
    )
    graph_editor = Neo4jGraphEditor(management_neo4j, ontology)
    node_changes = MySQLNodeChangeRepository(mysql)
    relation_changes = MySQLRelationChangeRepository(mysql)
    node_lookup = Neo4jNodeLookup(management_neo4j, ontology)
    node_publisher = Neo4jNodePublisher(management_neo4j, ontology)
    relation_publisher = Neo4jRelationPublisher(management_neo4j)
    documents = MySQLDocumentRepository(mysql)
    audit = MySQLAuditRepository(mysql)
    admins = MySQLAdminRepository(mysql)
    admin_sessions = MySQLAdminSessionRepository(mysql)
    account_login_available = settings.features.persistence and mysql.configured
    indexer = DocumentIndexService(
        settings.rag,
        retriever if isinstance(retriever, MilvusRetriever) else None,
        indexed_docs_ttl_seconds=settings.management.list_cache_ttl_seconds,
    )

    def clear_cache() -> None:
        # 缓存是增强能力：清不动也不能阻断管理操作（12.4）
        cache_admin.clear()

    runtime_status = ViewRuntimeStatus(
        check_health,
        indexer,
        cache_admin,
        model_admin=generator,
        ttl_seconds=settings.management.runtime_status_ttl_seconds,
    )

    def on_graph_changed() -> None:
        # 发布/撤回会改变关系类型与条数，筛选项缓存必须立即失效。
        graph_reader.invalidate_relation_types()

    def on_index_rebuilt(version: str) -> None:
        namespace_holder["value"] = make_cache_namespace(version)
        ask_question.refresh_cache_namespace(namespace_holder["value"])
        clear_cache()
        runtime_status.invalidate()
        indexer.invalidate_indexed_cache()

    def apply_config_value(key: str, value: str, *, refresh: bool = True) -> None:
        """把白名单配置直接作用到运行中的问答组件。

        检索类参数同时写入 `settings.rag` 与对应组件：`MilvusRetriever` /
        `Neo4jGraphRecall` 在每次查询时读 config，写回 settings 就能生效；
        `RagPipeline` / `ContextAssembler` 在构造时拷贝了部分值，需要显式 configure。
        切片参数只影响下一次重建索引，不假装已改变当前索引。
        """
        if not is_allowed(key):
            return
        normalized = normalize(key, value)
        converted = coerce_value(key, normalized)

        section, attr = SETTINGS_ATTRS.get(key, ("", ""))
        if section and attr:
            # Settings 及子配置是 frozen dataclass，但运行期热更新需要原地改；
            # 这是管理端「保存即生效」的唯一写入口，其他代码不直接改配置对象。
            object.__setattr__(getattr(settings, section), attr, converted)

        if key == "RAG_TOP_K":
            pipeline.configure(top_k=int(converted))
            assembler.configure(max_literature_items=int(converted))
            if isinstance(retriever, MilvusRetriever):
                retriever.configure(top_k=int(converted))
        elif key == "RAG_MIN_SCORE":
            pipeline.configure(min_score=float(converted))
        elif key == "RAG_MIXED_MIN_SCORE":
            pipeline.configure(mixed_min_score=float(converted))
        elif key == "RAG_MIXED_LIMIT":
            pipeline.configure(mixed_literature_limit=int(converted))
        elif key == "RAG_ALWAYS_RETRIEVE":
            pipeline.configure(always_retrieve=bool(converted))
        elif key == "GRAPH_RECALL_SUPPLEMENT_LIMIT":
            pipeline.configure(graph_supplement_limit=int(converted))
        elif key == "RAG_CONTEXT_CHAR_BUDGET":
            assembler.configure(char_budget=int(converted))
        elif key == "RAG_CONTEXT_CHUNK_CHARS":
            assembler.configure(chunk_chars=int(converted))
        elif key == "RAG_MAX_CHUNKS_PER_DOC":
            assembler.configure(max_chunks_per_doc=int(converted))
        elif key == "CACHE_TTL_SECONDS":
            if cache is not None:
                cache.configure(ttl_seconds=int(converted))
        elif key == "CACHE_MAX_ENTRIES":
            if cache is not None:
                cache.configure(max_entries=int(converted))
        elif key == "CHAT_HISTORY_TURNS":
            memory.configure(max_turns=int(converted))
        elif key == "CHAT_HISTORY_CHAR_BUDGET":
            memory.configure(char_budget=int(converted))
        elif key == "DEEPSEEK_MODEL":
            if generator is not None:
                generator.configure(model=str(converted))
        elif key == "DEEPSEEK_BASE_URL":
            if generator is not None:
                generator.configure(base_url=str(converted))

        if refresh:
            # 参数变了，旧答案不能继续命中缓存。
            clear_cache()
            runtime_status.invalidate()

        if is_index_rebuild_required(key):
            logger.warning("配置 %s 已保存；切片参数只在下次重建索引后生效", key)

    def apply_stored_overrides() -> None:
        """启动时把历史覆盖值重新作用到运行链路。"""
        if not (settings.features.persistence and mysql.configured):
            return
        try:
            rows = config_overrides.all()
        except Exception:
            logger.warning("读取配置覆盖项失败，本次启动使用基础配置", exc_info=True)
            return

        applied = False
        for key, value in rows.items():
            if not is_allowed(key):
                continue
            try:
                apply_config_value(key, value, refresh=False)
                applied = True
            except (TypeError, ValueError):
                logger.warning("忽略无效的配置覆盖项 %s=%s", key, value)
        if applied:
            clear_cache()
            runtime_status.invalidate()

    apply_stored_overrides()

    save_node = SaveNode(node_changes, audit, ontology)
    save_relation = SaveRelation(relation_changes, audit)

    def warmup() -> None:
        """把问答链路上的懒加载提前做掉：实体词典、向量模型、向量集合、BM25 分词器。

        顺序有讲究：词典最便宜、模型最贵，先便宜的，贵的失败了也不挡别的。
        """
        started = time.perf_counter()
        try:
            dictionary.load()
        except Exception:
            logger.warning("实体词典预热失败（首个问题会再试一次）", exc_info=True)
        if retriever is not None:
            # RetrieverPort 只保证 retrieve()，预热是可选能力
            warm = getattr(retriever, "warmup", None)
            if callable(warm):
                warm()
        if graph_recall is not None:
            # 实体链接索引同理：2.9 万个名字建索引约 190ms，不该算在首问头上
            warm = getattr(graph_recall, "warmup", None)
            if callable(warm):
                warm()
        if generator is not None:
            # 生成器同样懒建客户端：只预热 SDK 的 import 与客户端构造，不发请求
            prepare = getattr(generator, "prepare", None)
            if callable(prepare):
                prepare()
        logger.info("问答链路预热结束：%sms", int((time.perf_counter() - started) * 1000))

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
        answers=repository,
        knowledge=knowledge,
        expand_answer_evidence=ExpandAnswerEvidence(repository, knowledge),
        mgmt_login=LoginAdmin(
            admins, admin_sessions, audit, settings.management.session_ttl_seconds
        ),
        mgmt_logout=LogoutAdmin(admin_sessions, audit),
        mgmt_resolve_identity=ResolveAdminIdentity(admin_sessions, account_login_available),
        mgmt_list_admins=ListAdminUsers(admins) if account_login_available else None,
        mgmt_create_admin_user=CreateAdminUser(admins, audit)
        if account_login_available
        else None,
        mgmt_update_admin_user=UpdateAdminUser(admins, audit)
        if account_login_available
        else None,
        mgmt_reset_admin_password=ResetAdminUserPassword(admins, admin_sessions, audit)
        if account_login_available
        else None,
        mgmt_delete_admin_user=DeleteAdminUser(admins, admin_sessions, audit)
        if account_login_available
        else None,
        retriever=retriever,
        cache_namespace=cache_namespace,
        management_neo4j=management_neo4j,
        mgmt_view_graph=ViewGraph(graph_reader),
        mgmt_view_graph_nodes=ViewGraphNodes(graph_reader),
        mgmt_view_graph_relations=ViewGraphRelations(graph_reader),
        mgmt_list_graph_relation_types=ListGraphRelationTypes(graph_reader),
        mgmt_graph_editor=graph_editor,
        mgmt_delete_graph_node=DeleteGraphNode(
            graph_reader,
            graph_editor,
            node_changes,
            relation_changes,
            audit,
            clear_cache,
            on_graph_changed,
            on_dictionary_refresh=dictionary.refresh,
        ),
        mgmt_delete_graph_relation=DeleteGraphRelation(
            graph_reader,
            graph_editor,
            relation_changes,
            audit,
            clear_cache,
            on_graph_changed,
        ),
        mgmt_list_nodes=ListNodes(node_changes),
        mgmt_save_node=save_node,
        mgmt_import_nodes=ImportNodes(save_node),
        mgmt_change_node_status=ChangeNodeStatus(
            node_changes,
            node_publisher,
            audit,
            clear_cache,
            on_graph_changed,
            # 发布/撤回后刷新实体词典，新节点名不必重启即可被问答识别（TC-054）
            on_dictionary_refresh=dictionary.refresh,
        ),
        mgmt_delete_node=DeleteNode(
            node_changes,
            audit,
            graph_editor=graph_editor,
            relation_changes=relation_changes,
            invalidate_cache=clear_cache,
            on_graph_changed=on_graph_changed,
            on_dictionary_refresh=dictionary.refresh,
        ),
        ontology=ontology,
        mgmt_list_ontology_labels=ListOntologyLabels(ontology),
        mgmt_register_ontology_label=RegisterOntologyLabel(ontology, audit),
        mgmt_node_lookup=node_lookup,
        mgmt_list_relations=ListRelations(relation_changes),
        mgmt_save_relation=save_relation,
        mgmt_import_relations=ImportRelations(save_relation),
        mgmt_change_relation_status=ChangeRelationStatus(
            relation_changes, relation_publisher, node_lookup, audit, clear_cache, on_graph_changed
        ),
        mgmt_delete_relation=DeleteRelation(
            relation_changes,
            audit,
            graph_editor=graph_editor,
            invalidate_cache=clear_cache,
            on_graph_changed=on_graph_changed,
        ),
        mgmt_list_documents=ListDocuments(documents, indexer),
        mgmt_query_documents=QueryDocuments(documents, indexer),
        mgmt_list_document_chunks=ListDocumentChunks(documents, indexer),
        mgmt_upload_document=UploadDocument(documents, indexer, audit, on_index_rebuilt),
        mgmt_delete_document=DeleteDocument(documents, indexer, audit, on_index_rebuilt),
        mgmt_rebuild_index=RebuildDocumentIndex(documents, indexer, audit, on_index_rebuilt),
        mgmt_list_configs=ListConfigs(settings, config_overrides),
        mgmt_update_config=UpdateConfig(config_overrides, audit, apply_config_value),
        mgmt_runtime_status=runtime_status,
        mgmt_reset_model=ResetModelCircuit(generator, audit),
        mgmt_clear_cache=ClearAnswerCache(
            cache_admin, audit, on_cleared=runtime_status.invalidate
        ),
        mgmt_list_logs=ListRuntimeLogs(),
        mgmt_list_answers=ListAnswers(repository),
        mgmt_get_answer=GetAnswer(repository),
        mgmt_list_audit=ListAuditLogs(audit),
        warmup=warmup,
        consult_limiter=consult_limiter,
        login_limiter=login_limiter,
    )
