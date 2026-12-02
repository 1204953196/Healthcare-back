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
    min_score: float = 0.55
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
    # 这些块不受 dense 余弦门槛约束，避免字面对上的专有词被整条挡掉。
    # 评测里 1 个最优（all R@4 0.880→0.900）；2~3 会挤掉正确的 dense 块。
    sparse_reserve: int = 1
    # 稀疏名额的宽松余弦下限：0 表示不额外设限，只按融合排名取最好的几条。
    sparse_min_score: float = 0.0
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

    # 每次提问都检索（RAG 主链路）。设为 False 则退回「图谱答全就不检索」的老策略，
    # 仅建议在向量库不可用的过渡期临时打开
    always_retrieve: bool = True

    # 索引清单路径，记录版本指纹
    manifest_path: Path = field(default_factory=lambda: Path("./milvus_manifest.json"))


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
            min_score=_env_float("RAG_MIN_SCORE", rag_block.get("min_score", 0.55)),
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
                "RAG_SPARSE_MIN_SCORE", rag_block.get("sparse_min_score", 0.0)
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
            always_retrieve=_env_bool("RAG_ALWAYS_RETRIEVE", rag_block.get("always_retrieve", True)),
            manifest_path=Path(
                _env("RAG_MANIFEST_PATH", rag_block.get("manifest_path", "./milvus_manifest.json"))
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
        ),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例，供非依赖注入场景（脚本、测试）直接取用。"""
    return build_settings()
