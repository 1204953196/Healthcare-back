"""知识变更单模型。

事实源是 Neo4j：本模型只描述「一次待发布的变更」，不复制知识库内容。
只有 status=published 的变更单才对应图谱中的节点与关系。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# 节点标签白名单。与 consultation/infrastructure/neo4j_knowledge.py 的查询形状一致。
LABELS: tuple[str, ...] = (
    "Disease",
    "Symptom",
    "Drug",
    "Food",
    "Check",
    "Department",
    "Producer",
)

# 关系类型 → 目标标签。只允许这些边，避免管理端提交任意 Cypher（需求 12.7）。
RELATION_TARGETS: dict[str, str] = {
    "has_symptom": "Symptom",
    "recommand_drug": "Drug",
    "command_drug": "Drug",
    "do_eat": "Food",
    "no_eat": "Food",
    "need_check": "Check",
    "belongs_to": "Department",
    "acompany_with": "Disease",
    "produced_by": "Producer",
}

# 疾病节点上的文本字段，键名与图谱属性一致。
DISEASE_PROPERTIES: tuple[str, ...] = (
    "desc",
    "cause",
    "prevent",
    "cure_lasttime",
    "cure_way",
    "cure_prob",
    "easy_get",
)

STATUS_DRAFT = "draft"
STATUS_PENDING = "pending_review"
STATUS_APPROVED = "approved"
STATUS_PUBLISHED = "published"
STATUS_REJECTED = "rejected"

STATUSES: tuple[str, ...] = (
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_PUBLISHED,
    STATUS_REJECTED,
)


@dataclass(frozen=True)
class Relation:
    """从当前知识节点出发的一条关系。"""

    type: str
    target_label: str
    target_name: str

    def to_dict(self) -> dict[str, str]:
        return {
            "type": self.type,
            "target_label": self.target_label,
            "target_name": self.target_name,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Relation":
        return cls(
            type=str(raw.get("type", "")),
            target_label=str(raw.get("target_label", "")),
            target_name=str(raw.get("target_name", "")),
        )


@dataclass
class KnowledgeChange:
    """一条变更单。payload 经校验后才允许发布到图谱。"""

    change_id: str
    label: str
    name: str
    properties: dict[str, str] = field(default_factory=dict)
    relations: list[Relation] = field(default_factory=list)
    status: str = STATUS_DRAFT
    review_note: str = ""
    created_by: str = "admin"
    published_at: datetime | None = None
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    def payload(self) -> dict[str, Any]:
        return {
            "properties": dict(self.properties),
            "relations": [item.to_dict() for item in self.relations],
        }
