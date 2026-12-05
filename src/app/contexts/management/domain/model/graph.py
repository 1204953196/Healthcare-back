"""知识图谱实况的领域模型。

与 node_change / relation_change 不同，这里描述的是 Neo4j 中「已经存在的」节点和边，
用于管理端浏览实际知识结构，不参与提交—审核—发布流程。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GraphNode:
    id: str
    label: str
    labels: tuple[str, ...]
    name: str
    properties: dict[str, Any]


@dataclass(frozen=True)
class GraphRelation:
    id: str
    type: str
    source_id: str
    source_label: str
    source_name: str
    target_id: str
    target_label: str
    target_name: str
    properties: dict[str, Any]


@dataclass(frozen=True)
class GraphRelationType:
    """Neo4j 里实际存在的一种关系类型及其加载情况。"""

    type: str
    total: int
    loaded: int = 0


@dataclass(frozen=True)
class GraphSnapshot:
    total_nodes: int
    total_relations: int
    nodes: tuple[GraphNode, ...]
    relations: tuple[GraphRelation, ...]
    relation_types: tuple[GraphRelationType, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class GraphNodePage:
    """按 offset 分页返回的图谱节点；total 为库中真实总数。"""

    total: int
    items: tuple[GraphNode, ...]


@dataclass(frozen=True)
class GraphRelationPage:
    """按 offset 分页返回的图谱关系；total 为库中真实总数。"""

    total: int
    items: tuple[GraphRelation, ...]


@dataclass(frozen=True)
class GraphDeletion:
    """一次图谱删除实际影响的对象数。

    节点删除使用 DETACH DELETE，Neo4j 会一并删除 incident 边，
    因此 relationships 可能大于 0；关系删除只影响一条边。
    """

    nodes: int = 0
    relationships: int = 0


@dataclass(frozen=True)
class GraphNodeDeleteResult:
    """节点管理中的删除结果：图谱事实 + 流程表里的关联记录一起清掉。"""

    node: GraphNode
    deleted_nodes: int = 0
    deleted_relationships: int = 0
    deleted_relation_changes: int = 0
    deleted_node_changes: int = 0


@dataclass(frozen=True)
class GraphRelationDeleteResult:
    """关系管理中的删除结果：图谱边 + 对应的已发布变更单。"""

    relation: GraphRelation
    deleted_relationships: int = 0
    deleted_relation_changes: int = 0
