"""配置加载。

优先级（从低到高）：
    1. configs/base.yaml        所有环境共享
    2. configs/{env}.yaml       按 APP_ENV 覆盖，例如 dev.yaml
    3. 环境变量 / .env          敏感信息（密码、密钥）只走这一层

之所以把密码排除在 yaml 之外，是因为 yaml 会进版本库，而需求 13.3 要求
「访问凭证、密钥等敏感信息不得暴露」。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

# src/app/config.py -> src/app -> src -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "configs"
ENV_FILE = PROJECT_ROOT / ".env"

DEFAULT_ENV = "dev"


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
class RedisConfig:
    host: str
    port: int
    db: int
    ttl_seconds: int
    # 密码只从环境变量来（REDIS_PASSWORD），不写进 yaml。
    # 本地 Redis 常默认开了认证，没有这个字段缓存永远连不上。
    password: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host)


@dataclass(frozen=True)
class RagConfig:
    embedding_model: str
    milvus_uri: str
    collection: str
    top_k: int
    # 相关性门槛。中文文本的余弦相似度天然偏高，无关片段也能到 0.45 左右，
    # 所以这两个值必须实测标定，不能照搬英文经验值。
    min_score: float = 0.55
    score_margin: float = 0.10
    # 混合作答用更严的门槛：图谱已经答了主体，文献不够贴题就不加
    mixed_min_score: float = 0.60
    # 混合作答时最多引几段文献
    mixed_limit: int = 2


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
class Settings:
    """全部配置的汇总入口。"""

    env: str
    app: AppMeta
    server: ServerConfig
    features: FeatureFlags
    neo4j: Neo4jConfig
    mysql: MySQLConfig
    redis: RedisConfig
    rag: RagConfig
    llm: LLMConfig
    log_level: str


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


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并，override 的同名键覆盖 base。"""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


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
    """按环境组装 Settings。env 为空时读 APP_ENV，再缺省为 dev。"""
    load_dotenv()

    env_name = env or _env("APP_ENV", DEFAULT_ENV)
    merged = _merge(_read_yaml(CONFIG_DIR / "base.yaml"), _read_yaml(CONFIG_DIR / f"{env_name}.yaml"))

    app_block = merged.get("app", {})
    server_block = merged.get("server", {})
    log_block = merged.get("logging", {})
    features_block = merged.get("features", {})
    neo4j_block = merged.get("neo4j", {})
    mysql_block = merged.get("mysql", {})
    redis_block = merged.get("redis", {})
    rag_block = merged.get("rag", {})
    llm_block = merged.get("llm", {})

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
            database=_env("NEO4J_DATABASE", neo4j_block.get("database", "neo4j")),
        ),
        mysql=MySQLConfig(
            host=_env("MYSQL_HOST", mysql_block.get("host", "127.0.0.1")),
            port=_env_int("MYSQL_PORT", mysql_block.get("port", 3306)),
            user=_env("MYSQL_USER", mysql_block.get("user", "root")),
            password=_env("MYSQL_PASSWORD"),
            database=_env("MYSQL_DATABASE", mysql_block.get("database", "healthcare")),
        ),
        redis=RedisConfig(
            host=_env("REDIS_HOST", redis_block.get("host", "127.0.0.1")),
            port=_env_int("REDIS_PORT", redis_block.get("port", 6379)),
            db=_env_int("REDIS_DB", redis_block.get("db", 0)),
            ttl_seconds=_env_int("REDIS_TTL_SECONDS", redis_block.get("ttl_seconds", 300)),
            password=_env("REDIS_PASSWORD"),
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
        ),
        llm=LLMConfig(
            base_url=_env("DEEPSEEK_BASE_URL", llm_block.get("base_url", "https://api.deepseek.com")),
            model=_env("DEEPSEEK_MODEL", llm_block.get("model", "deepseek-chat")),
            api_key=_env("DEEPSEEK_API_KEY"),
        ),
        log_level=_env("LOG_LEVEL", log_block.get("level", "INFO")).upper(),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例，供非依赖注入场景（脚本、测试）直接取用。"""
    return build_settings()
