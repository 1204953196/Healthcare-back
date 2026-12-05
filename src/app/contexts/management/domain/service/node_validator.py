"""节点内容校验：标签 + 属性字段白名单。

标签白名单来自本体注册表（内置 7 类 + 后台注册类型），不再写死在代码里，
新增「疫苗」这类实体不需要改代码（TC-074）。
"""
from __future__ import annotations

from typing import Any

from app.contexts.management.domain.model.knowledge import allowed_properties
from app.contexts.management.domain.model.ontology import (
    OntologyRegistry,
    get_default_registry,
)
from app.contexts.management.domain.service.text_guard import MAX_TEXT, clean_text


def validate_node_payload(
    label: str,
    name: str,
    properties: dict[str, Any] | None,
    registry: OntologyRegistry | None = None,
) -> tuple[str, str, dict[str, str]]:
    """返回规范化后的 (label, name, properties)，失败抛 ValueError。"""
    ontology = registry or get_default_registry()
    if not ontology.has(label):
        raise ValueError("节点标签不在白名单内")

    clean_name = clean_text(name, "名称")
    allowed = set(allowed_properties(label, ontology))
    raw_properties = properties or {}
    if not isinstance(raw_properties, dict):
        raise ValueError("属性必须是对象")

    clean_properties: dict[str, str] = {}
    for key, value in raw_properties.items():
        if key not in allowed:
            raise ValueError(f"属性 {key} 不允许修改")
        if value in (None, ""):
            continue
        clean_properties[key] = clean_text(value, f"属性 {key}", MAX_TEXT)

    return label, clean_name, clean_properties
