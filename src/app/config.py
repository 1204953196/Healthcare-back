"""配置加载。

优先级（从低到高）：
    1. configs/base.yaml        唯一的配置文件，不再分 dev / prod
    2. 环境变量 / .env          敏感信息（密码、密钥）只走这一层

之所以把密码排除在 yaml 之外，是因为 yaml 会进版本库，而需求 13.3 要求
「访问凭证、密钥等敏感信息不得暴露」。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

# src/app/config.py -> src/app -> src -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "configs"
ENV_FILE = PROJECT_ROOT / ".env"


def resolve_project_path(path: Path | str) -> Path:
    """把配置里的路径变成可用路径：绝对路径直接用，相对路径按项目根解析。"""
    resolved = Path(path).expanduser()
    return resolved if resolved.is_absolute() else PROJECT_ROOT / resolved

# 不再区分 dev / prod：只有一套配置。保留该常量仅为健康检查等
# 展示字段（Settings.env）提供取值。
DEFAULT_ENV = "default"


# --------------------------------------------------------------------------- #
# 基础配置对象
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class AppMeta:
    """系统自身的身份信息。"""

    name: str
    version: str
    api_prefix: str


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int


@dataclass(frozen=True)
class FeatureFlags:
    """能力开关。关掉任何一项，问答主链路都不应中断。"""

    persistence: bool
    cache: bool
    rag: bool


@dataclass(frozen=True)
class Neo4jConfig:
    uri: str
    user: str
    password: str
    database: str

    @property
    def configured(self) -> bool:
        """没配密码时视为未配置，调用方据此降级。"""
        return bool(self.password)


@dataclass(frozen=True)
class MySQLConfig:
    host: str
    port: int
    user: str
    password: str
    database: str

    @property
    def configured(self) -> bool:
        return bool(self.password)


@dataclass(frozen=True)
class CacheConfig:
    """进程内重复问题缓存。会话状态不在这里，也不再依赖 Redis。"""

    ttl_seconds: int = 300
    max_entries: int = 512


@dataclass(frozen=True)
class RagConfig:
    """检索增强生成的全部可调参数。

    分成三组，调参时不该混着看：
        建库（chunk_size / overlap / embedding_model / retrieval_mode）—— 改了必须重建索引
        召回（candidates / top_k / min_score / margin / 双路权重）
        组装（context_char_budget / chunk_chars / max_chunks_per_doc / mixed_limit）
    """

    embedding_model: str
    milvus_uri: str
    collection: str
    top_k: int
    # 相关性门槛。中文文本的余弦相似度天然偏高，无关片段也能到 0.45 左右，
    # 所以这两个值必须实测标定，不能照搬英文经验值。
    # 门槛始终作用在「原始向量相似度」上，混合检索的融合分只决定排序。
    # 0.60 是业务硬下限（检索器里还有 MIN_COSINE_SIMILARITY 兜底），
    # 低于这个相似度的资料不计入答案；这里只能往上调，调低不会生效。
    min_score: float = 0.60
    score_margin: float = 0.10
    # 混合作答用更严的门槛：图谱已经答了主体，文献不够贴题就不加
    mixed_min_score: float = 0.60
    # 混合作答时最多引几段文献
    mixed_limit: int = 2

    # 召回候选数。向量检索先多取一些（比如 12），过完门槛再截到 top_k，
    # 这样「刚好差一点」的相关块不会被 top_k 提前砍掉
    candidates: int = 12
    # 混合检索：dense 稠密向量（语义）+ sparse BM25（关键词）双路加权融合。
    # retrieval_mode="dense" 时退回单路向量，旧索引缺 sparse 字段时也会自动回退。
    retrieval_mode: str = "hybrid"
    # 默认值与 configs/base.yaml 一致，均由 tests/eval/tune_recall.py 的 recall@k
    # 网格搜索标定（50 条问题，train 选参 / dev 复核）。详见 README「检索参数标定」。
    # 这些值会写进索引清单的版本指纹，改动后必须重新 `python -m app.ingest`。
    dense_weight: float = 0.7
    sparse_weight: float = 0.3
    sparse_candidates: int = 12
    # 融合算法：weighted = 两路各自 min-max 归一化后加权求和；
    # rrf = 倒数排名融合 Σ w/(rrf_k + rank)，不受分数量纲影响。
    # RRF 已实现且可切换，但本语料实测不如 weighted（train_obj 0.8021 vs 0.8292），
    # 因此默认仍是 weighted，RRF 保留为换语料后的备选。
    fusion: str = "weighted"
    rrf_k: int = 60
    # 稀疏名额：最终 top_k 里保证留给「BM25 独有命中」的位置数。
    # 这些块也必须过 60% 余弦硬门槛，只是不参与相对最高分的 score_margin 比较。
    # 评测里 1 个最优（all R@4 0.880→0.900）；2~3 会挤掉正确的 dense 块。
    sparse_reserve: int = 1
    # 稀疏名额的余弦下限；不能低于 0.60 的业务硬门槛，只能再往上加严。
    sparse_min_score: float = 0.60
    # 词法命中在排序里的权重。dense 模式下参与融合，hybrid 模式下只作同分微调
    lexical_weight: float = 0.35
    # 命中锚点块后，向前后各扩一块，补上被切断的上下文
    neighbor_expand: int = 1

    # 切片参数。写进索引清单，改了清单版本就变，缓存随之失效
    chunk_size: int = 400
    chunk_overlap: int = 80

    # 上下文预算（按字符估算，约等于中文 1 字 1 token）
    context_char_budget: int = 2400
    context_chunk_chars: int = 600
    max_chunks_per_doc: int = 2

    # 每次提问都检索（RAG 主链路）。设为 False 则简单问题（图谱已答全时）
    # 跳过检索直接回答——这正是 TC-030「自动判断是否需检索」的预期行为。
    # 默认 False：简单问题不白白多查一次向量库；复杂/开放问题仍照常检索。
    always_retrieve: bool = False

    # —— 知识图谱召回（与向量召回并行的第二路）——
    # 精确实体查询之外，再围绕问题实体召回一小片子图。它解决「用户说人话、
    # 图谱只认标准名」的缺口，也让「高血压和糖尿病有什么关系」这类关系问题
    # 能拿到图谱里的真实路径，而不是只靠文献。
    graph_recall_enabled: bool = True
    # 最多链接几个实体做种子。太多会把多个主题的子图混在一起
    graph_recall_max_entities: int = 3
    # 每类关系最多取几个邻居，保证热门实体（高血压挂了上千个药）不会刷屏
    graph_recall_per_relation: int = 4
    # 单次召回最多保留多少条事实（按相关性截断）
    graph_recall_max_items: int = 8
    # 结构化查询已有答案时，最多再补几条召回事实；避免召回挤掉精确答案
    graph_recall_supplement_limit: int = 6
    # 低于这个分的召回事实直接丢掉。意图不匹配的关系分数会明显低于门槛
    graph_recall_min_score: float = 0.55
    # 子图跳数。1 = 直接邻居；2 = 关系路径最多扩到两跳。
    # 邻居召回始终只取一跳，避免热门实体把整张图拖进来。
    graph_recall_hops: int = 2

    # 索引清单路径，记录版本指纹
    manifest_path: Path = field(default_factory=lambda: Path("./milvus_manifest.json"))
    # PDF 实际存放目录。docs/ 被移走后可用 LITERATURE_SOURCE_DIR 指向新位置；
    # 这里只决定「去哪里读文件」，向量库里存的仍只有切片内容。
    source_dir: Path = field(default_factory=lambda: Path("./docs"))


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    model: str
    api_key: str

    @property
    def configured(self) -> bool:
        """没配密钥时，问答走兜底回答，不报错。"""
        return bool(self.api_key)


@dataclass(frozen=True)
class ChatConfig:
    """多轮对话的参数。

    只有两个旋钮，但都很关键：
        history_turns       带几轮上文进提示词。太少指代消解不了，太多挤掉文献
        history_char_budget 历史的总字数上限，从最旧一轮开始丢
    """

    history_turns: int = 6
    history_char_budget: int = 1200


@dataclass(frozen=True)
class ManagementConfig:
    """管理端身份配置。管理人员只走数据库账号密码登录。"""

    session_ttl_seconds: int = 12 * 60 * 60
    # 运行总览的探活结果缓存秒数；0 表示每次刷新都重新探活
    runtime_status_ttl_seconds: float = 15.0
    # 列表页高频只读数据（向量库文献清单、图谱关系类型）的进程内缓存秒数。
    # 索引重建 / 图谱发布会主动失效，不靠 TTL 兜陈旧数据。
    list_cache_ttl_seconds: float = 120.0


@dataclass(frozen=True)
class SecurityConfig:
    """访问控制与限流（TC-069）。

    咨询侧默认不要求令牌：当前是内网部署，前端还没有账号体系，强制鉴权会让
    现有页面全部 401。公网 / 多租户部署时把 `consult_require_auth` 打开并配置
    `consult_tokens`，会话与问答接口即要求 `X-Consult-Token`。

    限流始终生效（可用 0 关闭）：会话创建 / 发消息按客户端 IP 计数；管理端
    登录按失败次数限流，成功登录后清零。
    """

    consult_require_auth: bool = False
    consult_tokens: tuple[str, ...] = ()
    consult_rate_limit_per_minute: int = 120
    login_max_failures: int = 5
    login_window_seconds: int = 60


@dataclass(frozen=True)
class Settings:
    """全部配置的汇总入口。"""

    env: str
    app: AppMeta
    server: ServerConfig
    features: FeatureFlags
    neo4j: Neo4jConfig
    mysql: MySQLConfig
    cache: CacheConfig
    rag: RagConfig
    llm: LLMConfig
    log_level: str
    chat: ChatConfig = field(default_factory=ChatConfig)
    management: ManagementConfig = field(default_factory=ManagementConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)


# --------------------------------------------------------------------------- #
# 读取辅助
# --------------------------------------------------------------------------- #
def load_dotenv(path: Path = ENV_FILE) -> None:
    """把 .env 里的键值写进 os.environ，已存在的环境变量优先。"""
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    return content or {}


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default) or default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    """读浮点型环境变量。值不合法就用默认值，不让一个环境变量搞崩启动。"""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #
def build_settings(env: str | None = None) -> Settings:
    """组装 Settings。env 仅供展示字段使用，不影响加载哪份配置。

    配置只来自 configs/base.yaml + 环境变量 / .env，不再按环境叠加 yaml。
    """
    load_dotenv()

    env_name = env or DEFAULT_ENV
    merged = _read_yaml(CONFIG_DIR / "base.yaml")

    app_block = merged.get("app", {})
    server_block = merged.get("server", {})
    log_block = merged.get("logging", {})
    features_block = merged.get("features", {})
    neo4j_block = merged.get("neo4j", {})
    mysql_block = merged.get("mysql", {})
    cache_block = merged.get("cache", {})
    rag_block = merged.get("rag", {})
    llm_block = merged.get("llm", {})
    chat_block = merged.get("chat", {})
    security_block = merged.get("security", {})

    return Settings(
        env=env_name,
        app=AppMeta(
            name=app_block.get("name", "Healthcare"),
            version=app_block.get("version", "0.1.0"),
            api_prefix=app_block.get("api_prefix", "/v1"),
        ),
        server=ServerConfig(
            host=_env("SERVER_HOST", server_block.get("host", "127.0.0.1")),
            port=_env_int("SERVER_PORT", server_block.get("port", 8000)),
        ),
        features=FeatureFlags(
            persistence=_env_bool("ENABLE_PERSISTENCE", features_block.get("persistence", False)),
            cache=_env_bool("ENABLE_CACHE", features_block.get("cache", False)),
            rag=_env_bool("ENABLE_RAG", features_block.get("rag", False)),
        ),
        neo4j=Neo4jConfig(
            uri=_env("NEO4J_URI", neo4j_block.get("uri", "bolt://127.0.0.1:7687")),
            user=_env("NEO4J_USER", neo4j_block.get("user", "neo4j")),
            password=_env("NEO4J_PASSWORD"),
            database=_env("NEO4J_DATABASE", neo4j_block.get("database", "health")),
        ),
        mysql=MySQLConfig(
            host=_env("MYSQL_HOST", mysql_block.get("host", "127.0.0.1")),
            port=_env_int("MYSQL_PORT", mysql_block.get("port", 3306)),
            user=_env("MYSQL_USER", mysql_block.get("user", "root")),
            password=_env("MYSQL_PASSWORD"),
            database=_env("MYSQL_DATABASE", mysql_block.get("database", "healthcare")),
        ),
        cache=CacheConfig(
            ttl_seconds=_env_int("CACHE_TTL_SECONDS", cache_block.get("ttl_seconds", 300)),
            max_entries=_env_int("CACHE_MAX_ENTRIES", cache_block.get("max_entries", 512)),
        ),
        rag=RagConfig(
            embedding_model=_env("EMBEDDING_MODEL", rag_block.get("embedding_model", "BAAI/bge-m3")),
            milvus_uri=_env("MILVUS_URI", rag_block.get("milvus_uri", "./milvus_literature.db")),
            collection=_env("MILVUS_COLLECTION", rag_block.get("collection", "medical_literature")),
            top_k=_env_int("RAG_TOP_K", rag_block.get("top_k", 4)),
            min_score=_env_float("RAG_MIN_SCORE", rag_block.get("min_score", 0.60)),
            score_margin=_env_float("RAG_SCORE_MARGIN", rag_block.get("score_margin", 0.10)),
            mixed_min_score=_env_float("RAG_MIXED_MIN_SCORE", rag_block.get("mixed_min_score", 0.60)),
            mixed_limit=_env_int("RAG_MIXED_LIMIT", rag_block.get("mixed_limit", 2)),
            candidates=_env_int("RAG_CANDIDATES", rag_block.get("candidates", 12)),
            # RETRIEVAL_MODE 是参考文档里的变量名；RAG_RETRIEVAL_MODE 作为同义别名
            retrieval_mode=_env(
                "RETRIEVAL_MODE", _env("RAG_RETRIEVAL_MODE", rag_block.get("retrieval_mode", "hybrid"))
            ).strip().lower(),
            dense_weight=_env_float("RAG_DENSE_WEIGHT", rag_block.get("dense_weight", 0.7)),
            sparse_weight=_env_float("RAG_SPARSE_WEIGHT", rag_block.get("sparse_weight", 0.3)),
            sparse_candidates=_env_int(
                "RAG_SPARSE_CANDIDATES", rag_block.get("sparse_candidates", 12)
            ),
            fusion=_env(
                "RAG_FUSION", rag_block.get("fusion", "weighted")
            ).strip().lower(),
            rrf_k=_env_int("RAG_RRF_K", rag_block.get("rrf_k", 60)),
            sparse_reserve=_env_int("RAG_SPARSE_RESERVE", rag_block.get("sparse_reserve", 1)),
            sparse_min_score=_env_float(
                "RAG_SPARSE_MIN_SCORE", rag_block.get("sparse_min_score", 0.60)
            ),
            lexical_weight=_env_float("RAG_LEXICAL_WEIGHT", rag_block.get("lexical_weight", 0.35)),
            neighbor_expand=_env_int("RAG_NEIGHBOR_EXPAND", rag_block.get("neighbor_expand", 1)),
            chunk_size=_env_int("RAG_CHUNK_SIZE", rag_block.get("chunk_size", 400)),
            chunk_overlap=_env_int("RAG_CHUNK_OVERLAP", rag_block.get("chunk_overlap", 80)),
            context_char_budget=_env_int(
                "RAG_CONTEXT_CHAR_BUDGET", rag_block.get("context_char_budget", 2400)
            ),
            context_chunk_chars=_env_int(
                "RAG_CONTEXT_CHUNK_CHARS", rag_block.get("context_chunk_chars", 600)
            ),
            max_chunks_per_doc=_env_int(
                "RAG_MAX_CHUNKS_PER_DOC", rag_block.get("max_chunks_per_doc", 2)
            ),
            always_retrieve=_env_bool("RAG_ALWAYS_RETRIEVE", rag_block.get("always_retrieve", False)),
            graph_recall_enabled=_env_bool(
                "GRAPH_RECALL_ENABLED", rag_block.get("graph_recall_enabled", True)
            ),
            graph_recall_max_entities=_env_int(
                "GRAPH_RECALL_MAX_ENTITIES", rag_block.get("graph_recall_max_entities", 3)
            ),
            graph_recall_per_relation=_env_int(
                "GRAPH_RECALL_PER_RELATION", rag_block.get("graph_recall_per_relation", 4)
            ),
            graph_recall_max_items=_env_int(
                "GRAPH_RECALL_MAX_ITEMS", rag_block.get("graph_recall_max_items", 8)
            ),
            graph_recall_supplement_limit=_env_int(
                "GRAPH_RECALL_SUPPLEMENT_LIMIT",
                rag_block.get("graph_recall_supplement_limit", 6),
            ),
            graph_recall_min_score=_env_float(
                "GRAPH_RECALL_MIN_SCORE", rag_block.get("graph_recall_min_score", 0.55)
            ),
            graph_recall_hops=_env_int(
                "GRAPH_RECALL_HOPS", rag_block.get("graph_recall_hops", 2)
            ),
            manifest_path=Path(
                _env("RAG_MANIFEST_PATH", rag_block.get("manifest_path", "./milvus_manifest.json"))
            ),
            source_dir=Path(
                _env("LITERATURE_SOURCE_DIR", rag_block.get("source_dir", "./docs"))
            ),
        ),
        llm=LLMConfig(
            base_url=_env("DEEPSEEK_BASE_URL", llm_block.get("base_url", "https://api.deepseek.com")),
            model=_env("DEEPSEEK_MODEL", llm_block.get("model", "deepseek-chat")),
            api_key=_env("DEEPSEEK_API_KEY"),
        ),
        log_level=_env("LOG_LEVEL", log_block.get("level", "INFO")).upper(),
        chat=ChatConfig(
            history_turns=_env_int("CHAT_HISTORY_TURNS", chat_block.get("history_turns", 6)),
            history_char_budget=_env_int(
                "CHAT_HISTORY_CHAR_BUDGET", chat_block.get("history_char_budget", 1200)
            ),
        ),
        management=ManagementConfig(
            session_ttl_seconds=_env_int("ADMIN_SESSION_TTL_SECONDS", 12 * 60 * 60),
            runtime_status_ttl_seconds=_env_float("ADMIN_RUNTIME_STATUS_TTL_SECONDS", 15.0),
            list_cache_ttl_seconds=_env_float("ADMIN_LIST_CACHE_TTL_SECONDS", 120.0),
        ),
        security=SecurityConfig(
            consult_require_auth=_env_bool(
                "CONSULT_REQUIRE_AUTH", security_block.get("consult_require_auth", False)
            ),
            consult_tokens=tuple(
                token.strip()
                for token in _env(
                    "CONSULT_API_TOKENS",
                    ",".join(security_block.get("consult_tokens", []) or []),
                ).split(",")
                if token.strip()
            ),
            consult_rate_limit_per_minute=_env_int(
                "CONSULT_RATE_LIMIT_PER_MINUTE",
                security_block.get("consult_rate_limit_per_minute", 120),
            ),
            login_max_failures=_env_int(
                "ADMIN_LOGIN_MAX_FAILURES", security_block.get("login_max_failures", 5)
            ),
            login_window_seconds=_env_int(
                "ADMIN_LOGIN_WINDOW_SECONDS", security_block.get("login_window_seconds", 60)
            ),
        ),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例，供非依赖注入场景（脚本、测试）直接取用。"""
    return build_settings()
