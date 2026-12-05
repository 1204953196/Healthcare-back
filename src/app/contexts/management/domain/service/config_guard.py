"""配置可见性、可改性与取值校验。

需求 13.3 要求敏感配置不能直接暴露；本次确认的口径是「脱敏可见」：
列表里能看到键名和脱敏后的值，但看不到原文。令牌、密码、密钥绝不写入覆盖表。

Phase 1 把管理端从「9 个固定旋钮」扩展为「检索 / 模型 / 开关」的配置中心：
- 能在运行中安全热更新的键，保存后立即作用到问答组件；
- 改切片/Embedding/功能开关的键，标明需要重启或重建索引，避免误以为已生效；
- 所有可改键都走同一个白名单与类型校验，前端只按 editable 渲染。
"""

from __future__ import annotations

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "NEO4J_PASSWORD",
        "MYSQL_PASSWORD",
        "DEEPSEEK_API_KEY",
    }
)

# --------------------------------------------------------------------------- #
# 分组：前端按 group 折叠/分区展示，后端不依赖顺序做逻辑
# --------------------------------------------------------------------------- #
GROUP_RETRIEVAL = "检索"
GROUP_CONTEXT = "上下文"
GROUP_CACHE = "缓存"
GROUP_CHAT = "对话"
GROUP_MODEL = "模型"
GROUP_FEATURE = "功能开关"
GROUP_CONNECTION = "连接"

# 运行中可热更新、不需要重启的键
HOT_KEYS: frozenset[str] = frozenset(
    {
        "RAG_TOP_K",
        "RAG_MIN_SCORE",
        "RAG_MIXED_MIN_SCORE",
        "RAG_MIXED_LIMIT",
        "RAG_ALWAYS_RETRIEVE",
        "RAG_SCORE_MARGIN",
        "RAG_CANDIDATES",
        "RAG_SPARSE_CANDIDATES",
        "RAG_DENSE_WEIGHT",
        "RAG_SPARSE_WEIGHT",
        "RAG_FUSION",
        "RAG_RRF_K",
        "RAG_SPARSE_RESERVE",
        "RAG_SPARSE_MIN_SCORE",
        "RAG_LEXICAL_WEIGHT",
        "RAG_NEIGHBOR_EXPAND",
        "RAG_RETRIEVAL_MODE",
        "RAG_CONTEXT_CHAR_BUDGET",
        "RAG_CONTEXT_CHUNK_CHARS",
        "RAG_MAX_CHUNKS_PER_DOC",
        "GRAPH_RECALL_MAX_ENTITIES",
        "GRAPH_RECALL_PER_RELATION",
        "GRAPH_RECALL_MAX_ITEMS",
        "GRAPH_RECALL_SUPPLEMENT_LIMIT",
        "GRAPH_RECALL_MIN_SCORE",
        "GRAPH_RECALL_HOPS",
        "CACHE_TTL_SECONDS",
        "CACHE_MAX_ENTRIES",
        "CHAT_HISTORY_TURNS",
        "CHAT_HISTORY_CHAR_BUDGET",
        "DEEPSEEK_MODEL",
        "DEEPSEEK_BASE_URL",
    }
)

# 写入覆盖表后必须重启进程才能完全生效的键。
# 目前没有开放这类键：功能开关和 Embedding 模型仍只读，
# 因为热切换会改变已加载的组件或索引维度，属于“能改但假装生效”的坏体验。
RESTART_KEYS: frozenset[str] = frozenset()

# 改完必须重建文献索引的键（切片参数）
REBUILD_KEYS: frozenset[str] = frozenset(
    {
        "RAG_CHUNK_SIZE",
        "RAG_CHUNK_OVERLAP",
    }
)

ALLOWED_OVERRIDES: frozenset[str] = HOT_KEYS | REBUILD_KEYS

_INT_KEYS: frozenset[str] = frozenset(
    {
        "RAG_TOP_K",
        "RAG_MIXED_LIMIT",
        "RAG_CANDIDATES",
        "RAG_SPARSE_CANDIDATES",
        "RAG_RRF_K",
        "RAG_SPARSE_RESERVE",
        "RAG_NEIGHBOR_EXPAND",
        "RAG_CONTEXT_CHAR_BUDGET",
        "RAG_CONTEXT_CHUNK_CHARS",
        "RAG_MAX_CHUNKS_PER_DOC",
        "RAG_CHUNK_SIZE",
        "RAG_CHUNK_OVERLAP",
        "GRAPH_RECALL_MAX_ENTITIES",
        "GRAPH_RECALL_PER_RELATION",
        "GRAPH_RECALL_MAX_ITEMS",
        "GRAPH_RECALL_SUPPLEMENT_LIMIT",
        "GRAPH_RECALL_HOPS",
        "CACHE_TTL_SECONDS",
        "CACHE_MAX_ENTRIES",
        "CHAT_HISTORY_TURNS",
        "CHAT_HISTORY_CHAR_BUDGET",
    }
)

_FLOAT_KEYS: frozenset[str] = frozenset(
    {
        "RAG_MIN_SCORE",
        "RAG_MIXED_MIN_SCORE",
        "RAG_SCORE_MARGIN",
        "RAG_DENSE_WEIGHT",
        "RAG_SPARSE_WEIGHT",
        "RAG_SPARSE_MIN_SCORE",
        "RAG_LEXICAL_WEIGHT",
        "GRAPH_RECALL_MIN_SCORE",
    }
)

_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "RAG_ALWAYS_RETRIEVE",
        "GRAPH_RECALL_ENABLED",
        "ENABLE_PERSISTENCE",
        "ENABLE_CACHE",
        "ENABLE_RAG",
    }
)

_ENUM_VALUES: dict[str, frozenset[str]] = {
    "RAG_FUSION": frozenset({"weighted", "rrf"}),
    "RAG_RETRIEVAL_MODE": frozenset({"hybrid", "dense"}),
}

_STRING_KEYS: frozenset[str] = frozenset(
    {"DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL", "EMBEDDING_MODEL"}
)

_GROUP_OF: dict[str, str] = {
    "RAG_TOP_K": GROUP_RETRIEVAL,
    "RAG_MIN_SCORE": GROUP_RETRIEVAL,
    "RAG_SCORE_MARGIN": GROUP_RETRIEVAL,
    "RAG_MIXED_MIN_SCORE": GROUP_RETRIEVAL,
    "RAG_MIXED_LIMIT": GROUP_RETRIEVAL,
    "RAG_CANDIDATES": GROUP_RETRIEVAL,
    "RAG_SPARSE_CANDIDATES": GROUP_RETRIEVAL,
    "RAG_DENSE_WEIGHT": GROUP_RETRIEVAL,
    "RAG_SPARSE_WEIGHT": GROUP_RETRIEVAL,
    "RAG_FUSION": GROUP_RETRIEVAL,
    "RAG_RRF_K": GROUP_RETRIEVAL,
    "RAG_SPARSE_RESERVE": GROUP_RETRIEVAL,
    "RAG_SPARSE_MIN_SCORE": GROUP_RETRIEVAL,
    "RAG_LEXICAL_WEIGHT": GROUP_RETRIEVAL,
    "RAG_NEIGHBOR_EXPAND": GROUP_RETRIEVAL,
    "RAG_RETRIEVAL_MODE": GROUP_RETRIEVAL,
    "RAG_CHUNK_SIZE": GROUP_RETRIEVAL,
    "RAG_CHUNK_OVERLAP": GROUP_RETRIEVAL,
    "EMBEDDING_MODEL": GROUP_RETRIEVAL,
    "RAG_CONTEXT_CHAR_BUDGET": GROUP_CONTEXT,
    "RAG_CONTEXT_CHUNK_CHARS": GROUP_CONTEXT,
    "RAG_MAX_CHUNKS_PER_DOC": GROUP_CONTEXT,
    "GRAPH_RECALL_ENABLED": GROUP_RETRIEVAL,
    "GRAPH_RECALL_MAX_ENTITIES": GROUP_RETRIEVAL,
    "GRAPH_RECALL_PER_RELATION": GROUP_RETRIEVAL,
    "GRAPH_RECALL_MAX_ITEMS": GROUP_RETRIEVAL,
    "GRAPH_RECALL_SUPPLEMENT_LIMIT": GROUP_RETRIEVAL,
    "GRAPH_RECALL_MIN_SCORE": GROUP_RETRIEVAL,
    "GRAPH_RECALL_HOPS": GROUP_RETRIEVAL,
    "CACHE_TTL_SECONDS": GROUP_CACHE,
    "CACHE_MAX_ENTRIES": GROUP_CACHE,
    "CHAT_HISTORY_TURNS": GROUP_CHAT,
    "CHAT_HISTORY_CHAR_BUDGET": GROUP_CHAT,
    "DEEPSEEK_MODEL": GROUP_MODEL,
    "DEEPSEEK_BASE_URL": GROUP_MODEL,
    "ENABLE_PERSISTENCE": GROUP_FEATURE,
    "ENABLE_CACHE": GROUP_FEATURE,
    "ENABLE_RAG": GROUP_FEATURE,
    "NEO4J_URI": GROUP_CONNECTION,
    "MYSQL_HOST": GROUP_CONNECTION,
}


def is_sensitive(key: str) -> bool:
    return key in SENSITIVE_KEYS


def is_allowed(key: str) -> bool:
    return key in ALLOWED_OVERRIDES


def is_restart_required(key: str) -> bool:
    return key in RESTART_KEYS


def is_index_rebuild_required(key: str) -> bool:
    return key in REBUILD_KEYS


def group_of(key: str) -> str:
    return _GROUP_OF.get(key, "其他")


def coerce_value(key: str, normalized: str):
    """把 normalize() 产出的字符串还原成配置对象需要的类型。"""
    if key in _BOOL_KEYS:
        return normalized == "true"
    if key in _FLOAT_KEYS:
        return float(normalized)
    if key in _INT_KEYS:
        return int(normalized)
    return normalized


# 配置键 -> (Settings 上的分区, 属性名)。启动时读取覆盖值时也复用这张表。
SETTINGS_ATTRS: dict[str, tuple[str, str]] = {
    "RAG_TOP_K": ("rag", "top_k"),
    "RAG_MIN_SCORE": ("rag", "min_score"),
    "RAG_SCORE_MARGIN": ("rag", "score_margin"),
    "RAG_MIXED_MIN_SCORE": ("rag", "mixed_min_score"),
    "RAG_MIXED_LIMIT": ("rag", "mixed_limit"),
    "RAG_CANDIDATES": ("rag", "candidates"),
    "RAG_SPARSE_CANDIDATES": ("rag", "sparse_candidates"),
    "RAG_DENSE_WEIGHT": ("rag", "dense_weight"),
    "RAG_SPARSE_WEIGHT": ("rag", "sparse_weight"),
    "RAG_FUSION": ("rag", "fusion"),
    "RAG_RRF_K": ("rag", "rrf_k"),
    "RAG_SPARSE_RESERVE": ("rag", "sparse_reserve"),
    "RAG_SPARSE_MIN_SCORE": ("rag", "sparse_min_score"),
    "RAG_LEXICAL_WEIGHT": ("rag", "lexical_weight"),
    "RAG_NEIGHBOR_EXPAND": ("rag", "neighbor_expand"),
    "RAG_RETRIEVAL_MODE": ("rag", "retrieval_mode"),
    "RAG_CHUNK_SIZE": ("rag", "chunk_size"),
    "RAG_CHUNK_OVERLAP": ("rag", "chunk_overlap"),
    "RAG_CONTEXT_CHAR_BUDGET": ("rag", "context_char_budget"),
    "RAG_CONTEXT_CHUNK_CHARS": ("rag", "context_chunk_chars"),
    "RAG_MAX_CHUNKS_PER_DOC": ("rag", "max_chunks_per_doc"),
    "RAG_ALWAYS_RETRIEVE": ("rag", "always_retrieve"),
    "GRAPH_RECALL_ENABLED": ("rag", "graph_recall_enabled"),
    "GRAPH_RECALL_MAX_ENTITIES": ("rag", "graph_recall_max_entities"),
    "GRAPH_RECALL_PER_RELATION": ("rag", "graph_recall_per_relation"),
    "GRAPH_RECALL_MAX_ITEMS": ("rag", "graph_recall_max_items"),
    "GRAPH_RECALL_SUPPLEMENT_LIMIT": ("rag", "graph_recall_supplement_limit"),
    "GRAPH_RECALL_MIN_SCORE": ("rag", "graph_recall_min_score"),
    "GRAPH_RECALL_HOPS": ("rag", "graph_recall_hops"),
    "CACHE_TTL_SECONDS": ("cache", "ttl_seconds"),
    "CACHE_MAX_ENTRIES": ("cache", "max_entries"),
    "CHAT_HISTORY_TURNS": ("chat", "history_turns"),
    "CHAT_HISTORY_CHAR_BUDGET": ("chat", "history_char_budget"),
    "DEEPSEEK_MODEL": ("llm", "model"),
    "DEEPSEEK_BASE_URL": ("llm", "base_url"),
}


def mask(key: str, value: str) -> str:
    """敏感项保留前 2 位作为识别线索，其余打码；空值保持空。"""
    if not is_sensitive(key) or not value:
        return value
    if len(value) <= 2:
        return "**"
    return f"{value[:2]}{'*' * 8}"


def normalize(key: str, value: str) -> str:
    """按配置类型做一次轻量校验，避免把乱字符串写进覆盖表。"""
    text = value.strip()

    if key in _BOOL_KEYS:
        lowered = text.lower()
        if lowered not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
            raise ValueError("布尔配置只能是 true / false")
        return "true" if lowered in {"1", "true", "yes", "on"} else "false"

    if key in _ENUM_VALUES:
        lowered = text.lower()
        if lowered not in _ENUM_VALUES[key]:
            raise ValueError(f"只能是 {' / '.join(sorted(_ENUM_VALUES[key]))}")
        return lowered

    if key in _FLOAT_KEYS:
        number = float(text)
        if not 0 <= number <= 1:
            raise ValueError("分数必须在 0~1 之间")
        return str(number)

    if key in _INT_KEYS:
        number = int(text)
        minimum = 1 if key in {"RAG_TOP_K", "RAG_RRF_K", "RAG_CHUNK_SIZE"} else 0
        if number < minimum:
            raise ValueError(f"数值不能小于 {minimum}")
        if key == "RAG_NEIGHBOR_EXPAND" and number > 5:
            raise ValueError("相邻扩展最多 5 块")
        return str(number)

    if key in _STRING_KEYS:
        if not text:
            raise ValueError("不能为空")
        if key == "DEEPSEEK_BASE_URL" and not text.startswith(("http://", "https://")):
            raise ValueError("模型地址必须以 http:// 或 https:// 开头")
        return text

    # 未识别的键不应该走到这里（is_allowed 已先拦），保守拒绝
    raise ValueError("不支持的配置项")
