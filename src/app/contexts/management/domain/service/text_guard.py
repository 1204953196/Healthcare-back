"""白名单文本校验：节点与关系子模块共用，避免两份规则漂移。"""
from __future__ import annotations

from typing import Any

MAX_NAME = 128
MAX_TEXT = 2000
FORBIDDEN = (";", "`", "\n", "\r", "MATCH", "MERGE", "DELETE", "CREATE", "DROP")


def clean_text(value: Any, field_name: str, maximum: int = MAX_NAME) -> str:
    """去掉首尾空白并拒绝注入片段；失败抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是文本")
    text = value.strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field_name} 长度必须在 1~{maximum} 之间")
    upper = text.upper()
    for token in FORBIDDEN:
        if token in upper:
            raise ValueError(f"{field_name} 含有不允许的字符")
    return text
