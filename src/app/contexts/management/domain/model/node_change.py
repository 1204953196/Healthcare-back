"""节点变更单：节点管理子模块自己的聚合根。

只描述节点本身（标签、名称、属性）与审核状态；不持有任何关系数据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.contexts.management.domain.model.knowledge import STATUS_DRAFT, NodeRef


@dataclass
class NodeChange:
    change_id: str
    label: str
    name: str
    properties: dict[str, str] = field(default_factory=dict)
    status: str = STATUS_DRAFT
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    @property
    def ref(self) -> NodeRef:
        return NodeRef(label=self.label, name=self.name)

    def payload(self) -> dict[str, Any]:
        return {"properties": dict(self.properties)}
