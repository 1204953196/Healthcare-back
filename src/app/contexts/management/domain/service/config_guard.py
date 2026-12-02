"""配置可见性与可改性规则。

需求 13.3 要求敏感配置不能直接暴露；本次确认的口径是「脱敏可见」：
列表里能看到键名和脱敏后的值，但看不到原文。令牌、密码、密钥绝不写入覆盖表。
"""
from __future__ import annotations

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "NEO4J_PASSWORD",
        "MYSQL_PASSWORD",
        "DEEPSEEK_API_KEY",
    }
)

# 允许管理端修改的键。修改写入 management_config_overrides，下次启动生效。
ALLOWED_OVERRIDES: frozenset[str] = frozenset(
    {
        "RAG_TOP_K",
        "RAG_MIN_SCORE",
        "RAG_MIXED_MIN_SCORE",
        "RAG_MIXED_LIMIT",
        "RAG_ALWAYS_RETRIEVE",
        "CACHE_TTL_SECONDS",
        "CACHE_MAX_ENTRIES",
        "CHAT_HISTORY_TURNS",
        "CHAT_HISTORY_CHAR_BUDGET",
    }
)


def is_sensitive(key: str) -> bool:
    return key in SENSITIVE_KEYS


def mask(key: str, value: str) -> str:
    """敏感项保留前 2 位作为识别线索，其余打码；空值保持空。"""
    if not is_sensitive(key) or not value:
        return value
    if len(value) <= 2:
        return "**"
    return f"{value[:2]}{'*' * 8}"


def is_allowed(key: str) -> bool:
    return key in ALLOWED_OVERRIDES


def normalize(key: str, value: str) -> str:
    """按配置类型做一次轻量校验，避免把乱字符串写进覆盖表。"""
    text = value.strip()
    if key == "RAG_ALWAYS_RETRIEVE":
        lowered = text.lower()
        if lowered not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
            raise ValueError("布尔配置只能是 true / false")
        return "true" if lowered in {"1", "true", "yes", "on"} else "false"
    if key in {"RAG_MIN_SCORE", "RAG_MIXED_MIN_SCORE"}:
        number = float(text)
        if not 0 <= number <= 1:
            raise ValueError("分数必须在 0~1 之间")
        return str(number)
    number = int(text)
    if number < 0:
        raise ValueError("数值不能为负")
    return str(number)
