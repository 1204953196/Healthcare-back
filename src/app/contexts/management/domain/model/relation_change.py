"""关系变更单：关系管理子模块自己的聚合根。

关系只持有源/目标节点引用（NodeRef）、关系类型与审核状态；
不复制节点属性，也不依赖节点变更单。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.contexts.management.domain.model.knowledge import STATUS_DRAFT, NodeRef


@dataclass
class RelationChange:
    change_id: str
    source: NodeRef
    type: str
    target: NodeRef
    status: str = STATUS_DRAFT
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    def payload(self) -> dict[str, Any]:
        return {
            "source_label": self.source.label,
            "source_name": self.source.name,
            "type": self.type,
            "target_label": self.target.label,
            "target_name": self.target.name,
        }
