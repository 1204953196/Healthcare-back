"""关系内容校验：关系类型、两端节点标签与注入片段白名单。"""
from __future__ import annotations

from typing import Any

from app.contexts.management.domain.model.knowledge import RELATION_SCHEMAS, NodeRef
from app.contexts.management.domain.service.text_guard import clean_text


def validate_relation_payload(
    source_label: str,
    source_name: str,
    type: str,
    target_label: str,
    target_name: str,
) -> tuple[NodeRef, str, NodeRef]:
    """返回规范化后的 (source, type, target)，失败抛 ValueError。

    target_label 可由调用方省略（前端会按关系类型自动带出），这里以白名单为准回填。
    """
    schema = RELATION_SCHEMAS.get(type)
    if schema is None:
        raise ValueError("关系类型不在本体白名单内")
    if source_label not in schema.source_labels:
        raise ValueError("源节点标签与关系类型不匹配")
    if target_label and target_label != schema.target_label:
        raise ValueError("关系目标标签与类型不匹配")

    source = NodeRef(
        label=source_label,
        name=clean_text(source_name, "源节点名称"),
    )
    target = NodeRef(
        label=schema.target_label,
        name=clean_text(target_name, "目标节点名称"),
    )
    return source, type, target
