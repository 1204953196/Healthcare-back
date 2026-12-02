"""知识内容校验。

原则：白名单 + 参数化。管理端不允许提交原始 Cypher，
标签、关系、字段名都只能从常量里选，值只作为参数传入（需求 12.7 / 13.1）。
"""
from __future__ import annotations

from typing import Any

from app.contexts.management.domain.model.knowledge import (
    DISEASE_PROPERTIES,
    LABELS,
    RELATION_TARGETS,
    Relation,
)

MAX_NAME = 128
MAX_TEXT = 2000
MAX_RELATIONS = 50
FORBIDDEN = (";", "`", "\n", "\r", "MATCH", "MERGE", "DELETE", "CREATE", "DROP")


def _text(value: Any, field_name: str, maximum: int) -> str:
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


def validate_payload(
    label: str,
    name: str,
    properties: dict[str, Any] | None,
    relations: list[dict[str, Any]] | None,
) -> tuple[str, str, dict[str, str], list[Relation]]:
    """返回规范化后的 (label, name, properties, relations)。

    校验失败抛 ValueError，由用例层转成 InvalidKnowledgePayloadError。
    """
    if label not in LABELS:
        raise ValueError("节点标签不在白名单内")

    clean_name = _text(name, "名称", MAX_NAME)
    allowed_properties = set(DISEASE_PROPERTIES) if label == "Disease" else {"desc"}
    raw_properties = properties or {}
    if not isinstance(raw_properties, dict):
        raise ValueError("属性必须是对象")

    clean_properties: dict[str, str] = {}
    for key, value in raw_properties.items():
        if key not in allowed_properties:
            raise ValueError(f"属性 {key} 不允许修改")
        if value in (None, ""):
            continue
        clean_properties[key] = _text(value, f"属性 {key}", MAX_TEXT)

    raw_relations = relations or []
    if not isinstance(raw_relations, list) or len(raw_relations) > MAX_RELATIONS:
        raise ValueError(f"关系数量不能超过 {MAX_RELATIONS}")

    clean_relations: list[Relation] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_relations:
        if not isinstance(item, dict):
            raise ValueError("关系必须是对象")
        rel_type = str(item.get("type", ""))
        expected_label = RELATION_TARGETS.get(rel_type)
        if expected_label is None:
            raise ValueError("关系类型不在白名单内")
        if item.get("target_label") != expected_label:
            raise ValueError("关系目标标签与类型不匹配")
        target_name = _text(item.get("target_name"), "关系目标名称", MAX_NAME)
        marker = (rel_type, target_name)
        if marker in seen:
            continue
        seen.add(marker)
        clean_relations.append(
            Relation(type=rel_type, target_label=expected_label, target_name=target_name)
        )

    return label, clean_name, clean_properties, clean_relations
