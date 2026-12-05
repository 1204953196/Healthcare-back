"""图谱实况只读端口。"""
from __future__ import annotations

from typing import Protocol

from app.contexts.management.domain.model.graph import (
    GraphDeletion,
    GraphNode,
    GraphNodePage,
    GraphRelation,
    GraphRelationPage,
    GraphRelationType,
    GraphSnapshot,
)


class GraphReader(Protocol):
    def snapshot(self, node_limit: int = 2000, relation_limit: int = 5000) -> GraphSnapshot:
        """当前图谱快照：节点、关系与关系类型统计。"""

    def list_nodes(
        self, offset: int = 0, limit: int = 20, keyword: str = "", label: str = ""
    ) -> GraphNodePage:
        """按条件分页读取节点。"""

    def list_relations(
        self,
        offset: int = 0,
        limit: int = 20,
        relation_type: str = "",
        keyword: str = "",
        source_name: str = "",
        target_name: str = "",
    ) -> GraphRelationPage:
        """按条件分页读取关系。"""

    def list_relation_types(self) -> tuple[GraphRelationType, ...]:
        """Neo4j 中真实存在的关系类型及条数。"""

    def find_node(self, node_id: str) -> GraphNode | None:
        """按 elementId 读取单个节点；不存在时返回 None。"""

    def find_relation(self, relation_id: str) -> GraphRelation | None:
        """按 elementId 读取单条关系；不存在时返回 None。"""


class GraphEditor(Protocol):
    """已发布图谱的写端口。

    管理端允许直接维护图谱事实：删除节点时由 Neo4j 级联删除 incident 边，
    删除关系只影响这一条边，关系类型变更只改这一条边的类型。
    所有 Cypher 由适配器内部构造，业务值只走参数。
    """

    def delete_node(self, node_id: str) -> GraphDeletion:
        """按 elementId 删除节点，并级联删除它的所有关系。"""

    def delete_node_by_ref(self, label: str, name: str) -> GraphDeletion:
        """按标签 + 名称删除节点，供删除已发布节点变更单时使用。"""

    def delete_relation(self, relation_id: str) -> GraphDeletion:
        """按 elementId 删除一条关系。"""

    def delete_relation_by_ref(
        self,
        source_label: str,
        source_name: str,
        relation_type: str,
        target_label: str,
        target_name: str,
    ) -> GraphDeletion:
        """按端点 + 类型删除一条关系，供删除已发布关系变更单时使用。"""
