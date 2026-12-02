"""领域对象 / 基础设施字典 → 传输模型。"""
from __future__ import annotations

from app.contexts.management.domain.model.knowledge import KnowledgeChange
from app.contexts.management.interfaces.http.schemas import KnowledgeItem, RelationItem


def to_knowledge_item(change: KnowledgeChange) -> KnowledgeItem:
    return KnowledgeItem(
        change_id=change.change_id,
        label=change.label,
        name=change.name,
        status=change.status,
        review_note=change.review_note,
        created_by=change.created_by,
        properties=dict(change.properties),
        relations=[
            RelationItem(
                type=item.type,
                target_label=item.target_label,
                target_name=item.target_name,
            )
            for item in change.relations
        ],
        published_at=change.published_at,
        created_at=change.created_at,
        updated_at=change.updated_at,
    )
