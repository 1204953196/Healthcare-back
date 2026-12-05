"""领域对象 / 基础设施字典 → 传输模型。"""
from __future__ import annotations

from app.contexts.management.domain.model.graph import (
    GraphNodeDeleteResult,
    GraphNodePage,
    GraphRelation,
    GraphRelationDeleteResult,
    GraphRelationPage,
    GraphRelationType,
    GraphSnapshot,
)
from app.contexts.management.domain.model.node_change import NodeChange
from app.contexts.management.domain.model.relation_change import RelationChange
from app.contexts.management.interfaces.http.schemas import (
    GraphMutationResult,
    GraphNodeItem,
    GraphNodeList,
    GraphRelationItem,
    GraphRelationList,
    GraphRelationTypeItem,
    GraphRelationTypeList,
    GraphSnapshotResponse,
    NodeItem,
    RelationItem,
)


def to_node_item(node: NodeChange) -> NodeItem:
    return NodeItem(
        change_id=node.change_id,
        label=node.label,
        name=node.name,
        status=node.status,
        review_note=node.review_note,
        created_by=node.created_by,
        properties=dict(node.properties),
        published_at=node.published_at,
        created_at=node.created_at,
        updated_at=node.updated_at,
    )


def to_relation_item(change: RelationChange) -> RelationItem:
    return RelationItem(
        change_id=change.change_id,
        source_label=change.source.label,
        source_name=change.source.name,
        type=change.type,
        target_label=change.target.label,
        target_name=change.target.name,
        status=change.status,
        review_note=change.review_note,
        created_by=change.created_by,
        published_at=change.published_at,
        created_at=change.created_at,
        updated_at=change.updated_at,
    )


def to_graph_snapshot(
    snapshot: GraphSnapshot, node_limit: int, relation_limit: int
) -> GraphSnapshotResponse:
    relation_counts: dict[str, int] = {}
    for relation in snapshot.relations:
        relation_counts[relation.source_id] = relation_counts.get(relation.source_id, 0) + 1
        relation_counts[relation.target_id] = relation_counts.get(relation.target_id, 0) + 1

    return GraphSnapshotResponse(
        total_nodes=snapshot.total_nodes,
        total_relations=snapshot.total_relations,
        nodes=[
            GraphNodeItem(
                id=node.id,
                label=node.label,
                labels=list(node.labels),
                name=node.name,
                properties=dict(node.properties),
                relation_count=relation_counts.get(node.id, 0),
            )
            for node in snapshot.nodes
        ],
        relations=[
            GraphRelationItem(
                id=relation.id,
                type=relation.type,
                source_id=relation.source_id,
                source_label=relation.source_label,
                source_name=relation.source_name,
                target_id=relation.target_id,
                target_label=relation.target_label,
                target_name=relation.target_name,
                properties=dict(relation.properties),
            )
            for relation in snapshot.relations
        ],
        relation_types=[
            GraphRelationTypeItem(
                type=item.type,
                total=item.total,
                loaded=item.loaded,
            )
            for item in snapshot.relation_types
        ],
        node_limit=node_limit,
        relation_limit=relation_limit,
    )


def to_graph_node_list(page: GraphNodePage) -> GraphNodeList:
    return GraphNodeList(
        total=page.total,
        items=[
            GraphNodeItem(
                id=node.id,
                label=node.label,
                labels=list(node.labels),
                name=node.name,
                properties=dict(node.properties),
                relation_count=0,
            )
            for node in page.items
        ],
    )


def to_graph_relation_list(page: GraphRelationPage) -> GraphRelationList:
    return GraphRelationList(
        total=page.total,
        items=[to_graph_relation_item(relation) for relation in page.items],
    )


def to_graph_relation_item(relation: GraphRelation) -> GraphRelationItem:
    return GraphRelationItem(
        id=relation.id,
        type=relation.type,
        source_id=relation.source_id,
        source_label=relation.source_label,
        source_name=relation.source_name,
        target_id=relation.target_id,
        target_label=relation.target_label,
        target_name=relation.target_name,
        properties=dict(relation.properties),
    )


def to_node_delete_result(result: GraphNodeDeleteResult) -> GraphMutationResult:
    return GraphMutationResult(
        deleted_nodes=result.deleted_nodes,
        deleted_relationships=result.deleted_relationships,
        deleted_relation_changes=result.deleted_relation_changes,
        deleted_node_changes=result.deleted_node_changes,
    )


def to_relation_delete_result(result: GraphRelationDeleteResult) -> GraphMutationResult:
    return GraphMutationResult(
        deleted_relationships=result.deleted_relationships,
        deleted_relation_changes=result.deleted_relation_changes,
    )


def to_graph_relation_type_list(
    types: tuple[GraphRelationType, ...],
) -> GraphRelationTypeList:
    return GraphRelationTypeList(
        items=[
            GraphRelationTypeItem(type=item.type, total=item.total)
            for item in types
        ],
    )
