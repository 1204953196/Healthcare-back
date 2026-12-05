"""图谱浏览与维护用例：读取当前知识图谱实况，并维护已发布事实。"""
from __future__ import annotations

import logging
from typing import Callable

from app.contexts.management.domain.model.graph import (
    GraphNodeDeleteResult,
    GraphNodePage,
    GraphRelationDeleteResult,
    GraphRelationPage,
    GraphRelationType,
    GraphSnapshot,
)
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.graph import GraphEditor, GraphReader
from app.contexts.management.domain.port.node import NodeChangeRepository
from app.contexts.management.domain.port.relation import RelationChangeRepository
from app.shared.errors import GraphItemNotFoundError, GraphMutationError

logger = logging.getLogger(__name__)


class ViewGraph:
    def __init__(self, reader: GraphReader) -> None:
        self._reader = reader

    def execute(
        self, node_limit: int = 2000, relation_limit: int = 5000
    ) -> GraphSnapshot:
        return self._reader.snapshot(
            node_limit=max(1, node_limit), relation_limit=max(1, relation_limit)
        )


class ViewGraphNodes:
    """节点分页清单：筛选下推到图谱，total 与当前页使用同一组条件。"""

    def __init__(self, reader: GraphReader) -> None:
        self._reader = reader

    def execute(
        self,
        offset: int = 0,
        limit: int = 20,
        keyword: str = "",
        label: str = "",
    ) -> GraphNodePage:
        return self._reader.list_nodes(
            offset=max(0, offset),
            limit=max(1, limit),
            keyword=keyword,
            label=label,
        )


class ViewGraphRelations:
    """关系分页清单：按 offset 分批读取，可按类型、端点与关键词过滤。"""

    def __init__(self, reader: GraphReader) -> None:
        self._reader = reader

    def execute(
        self,
        offset: int = 0,
        limit: int = 20,
        relation_type: str = "",
        keyword: str = "",
        source_name: str = "",
        target_name: str = "",
    ) -> GraphRelationPage:
        return self._reader.list_relations(
            offset=max(0, offset),
            limit=max(1, limit),
            relation_type=relation_type,
            keyword=keyword,
            source_name=source_name,
            target_name=target_name,
        )


class ListGraphRelationTypes:
    """关系类型清单：为筛选器提供完整选项，不随当前页变化。"""

    def __init__(self, reader: GraphReader) -> None:
        self._reader = reader

    def execute(self) -> tuple[GraphRelationType, ...]:
        return self._reader.list_relation_types()


class DeleteGraphNode:
    """删除图谱节点：图谱边随节点级联删除，流程表里的相关记录同步清理。

    节点管理把「变更单」和「图谱」放在同一页后，图谱行也必须能删。
    只删 Neo4j 不清理 MySQL 会留下两类幽灵数据：
    1. 已发布的节点变更单仍然显示「已发布」，但图谱里已经没有这个节点；
    2. 引用该节点的关系变更单永远无法再发布。
    """

    def __init__(
        self,
        reader: GraphReader,
        editor: GraphEditor,
        node_changes: NodeChangeRepository,
        relation_changes: RelationChangeRepository,
        audit: AuditRepository,
        invalidate_cache: Callable[[], None],
        on_graph_changed: Callable[[], None] | None = None,
        on_dictionary_refresh: Callable[[], None] | None = None,
    ) -> None:
        self._reader = reader
        self._editor = editor
        self._node_changes = node_changes
        self._relation_changes = relation_changes
        self._audit = audit
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed
        self._on_dictionary_refresh = on_dictionary_refresh

    def execute(self, node_id: str, operator: str = "admin") -> GraphNodeDeleteResult:
        node = self._reader.find_node(node_id)
        if node is None:
            raise GraphItemNotFoundError()
        try:
            deletion = self._editor.delete_node(node_id)
        except Exception as exc:
            logger.exception("图谱节点删除失败：%s", node_id)
            raise GraphMutationError(detail=str(exc)) from exc

        relation_changes = self._relation_changes.delete_by_endpoint(node.label, node.name)
        node_changes = self._node_changes.delete_published_by_label_name(node.label, node.name)
        self._after_change()
        self._audit.append(
            "graph.node.delete",
            "graph_node",
            node_id,
            {
                "label": node.label,
                "name": node.name,
                "relationships": deletion.relationships,
                "relation_changes": relation_changes,
                "node_changes": node_changes,
            },
            operator,
        )
        return GraphNodeDeleteResult(
            node=node,
            deleted_nodes=deletion.nodes,
            deleted_relationships=deletion.relationships,
            deleted_relation_changes=relation_changes,
            deleted_node_changes=node_changes,
        )

    def _after_change(self) -> None:
        self._invalidate_cache()
        if self._on_graph_changed is not None:
            self._on_graph_changed()
        if self._on_dictionary_refresh is not None:
            try:
                self._on_dictionary_refresh()
            except Exception:
                logger.exception("删除图谱节点后刷新实体词典失败，旧名称可能暂时仍可被识别")


class DeleteGraphRelation:
    """删除图谱关系：只删这一条边，并同步清理对应的已发布变更单。"""

    def __init__(
        self,
        reader: GraphReader,
        editor: GraphEditor,
        relation_changes: RelationChangeRepository,
        audit: AuditRepository,
        invalidate_cache: Callable[[], None],
        on_graph_changed: Callable[[], None] | None = None,
    ) -> None:
        self._reader = reader
        self._editor = editor
        self._relation_changes = relation_changes
        self._audit = audit
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed

    def execute(
        self, relation_id: str, operator: str = "admin"
    ) -> GraphRelationDeleteResult:
        relation = self._reader.find_relation(relation_id)
        if relation is None:
            raise GraphItemNotFoundError()
        try:
            deletion = self._editor.delete_relation(relation_id)
        except Exception as exc:
            logger.exception("图谱关系删除失败：%s", relation_id)
            raise GraphMutationError(detail=str(exc)) from exc

        changes = self._relation_changes.delete_published_by_edge(
            relation.source_label,
            relation.source_name,
            relation.type,
            relation.target_label,
            relation.target_name,
        )
        self._invalidate_cache()
        if self._on_graph_changed is not None:
            self._on_graph_changed()
        self._audit.append(
            "graph.relation.delete",
            "graph_relation",
            relation_id,
            {
                "source": f"{relation.source_label}/{relation.source_name}",
                "type": relation.type,
                "target": f"{relation.target_label}/{relation.target_name}",
                "relation_changes": changes,
            },
            operator,
        )
        return GraphRelationDeleteResult(
            relation=relation,
            deleted_relationships=deletion.relationships,
            deleted_relation_changes=changes,
        )
