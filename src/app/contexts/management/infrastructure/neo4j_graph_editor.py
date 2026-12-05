"""已发布图谱的写适配器：删除节点 / 关系，变更关系类型。

节点管理统一管理变更单与图谱：删除节点时使用 Neo4j 的 DETACH DELETE，
一条语句内连带删除 incident 边，避免出现「节点没了、边还挂着」的半成品。
关系删除与类型变更都只影响单条边。

Cypher 由本适配器内部构造：标签、关系类型只允许来自本体白名单，
业务值全部参数化；不向调用方开放原始 Cypher（需求 12.7 / 13.1）。
"""
from __future__ import annotations

import logging

from app.contexts.management.domain.model.graph import GraphDeletion
from app.contexts.management.domain.model.knowledge import RELATION_SCHEMAS
from app.contexts.management.domain.model.ontology import OntologyRegistry, get_default_registry
from app.contexts.management.domain.port.graph import GraphEditor
from app.contexts.management.infrastructure.management_neo4j_client import ManagementNeo4jClient

logger = logging.getLogger(__name__)


class Neo4jGraphEditor(GraphEditor):
    def __init__(
        self, client: ManagementNeo4jClient, registry: OntologyRegistry | None = None
    ) -> None:
        self._client = client
        self._registry = registry or get_default_registry()

    # ------------------------------------------------------------------ 节点
    def delete_node(self, node_id: str) -> GraphDeletion:
        cypher = "MATCH (n) WHERE elementId(n) = $id DETACH DELETE n"
        counts = self._client.write(cypher, {"id": node_id})
        logger.info(
            "图谱节点已删除：%s（连带关系 %s 条）", node_id, counts["relationships_deleted"]
        )
        return GraphDeletion(
            nodes=counts["nodes_deleted"],
            relationships=counts["relationships_deleted"],
        )

    def delete_node_by_ref(self, label: str, name: str) -> GraphDeletion:
        if not self._registry.has(label):
            raise ValueError("节点标签不在白名单内")
        cypher = f"MATCH (n:{label} {{name: $name}}) DETACH DELETE n"
        counts = self._client.write(cypher, {"name": name})
        logger.info(
            "图谱节点已按名称删除：%s/%s（连带关系 %s 条）",
            label,
            name,
            counts["relationships_deleted"],
        )
        return GraphDeletion(
            nodes=counts["nodes_deleted"],
            relationships=counts["relationships_deleted"],
        )

    # ------------------------------------------------------------------ 关系
    def delete_relation(self, relation_id: str) -> GraphDeletion:
        cypher = "MATCH ()-[r]->() WHERE elementId(r) = $id DELETE r"
        counts = self._client.write(cypher, {"id": relation_id})
        logger.info("图谱关系已删除：%s", relation_id)
        return GraphDeletion(relationships=counts["relationships_deleted"])

    def delete_relation_by_ref(
        self,
        source_label: str,
        source_name: str,
        relation_type: str,
        target_label: str,
        target_name: str,
    ) -> GraphDeletion:
        schema = RELATION_SCHEMAS.get(relation_type)
        if schema is None:
            raise ValueError("关系类型不在本体白名单内")
        if source_label not in schema.source_labels:
            raise ValueError("源节点标签与关系类型不匹配")
        if target_label != schema.target_label:
            raise ValueError("目标节点标签与关系类型不匹配")
        cypher = (
            f"MATCH (a:{source_label} {{name: $source_name}})"
            f"-[r:{relation_type}]->"
            f"(b:{target_label} {{name: $target_name}}) DELETE r"
        )
        counts = self._client.write(
            cypher, {"source_name": source_name, "target_name": target_name}
        )
        logger.info(
            "图谱关系已按端点删除：%s/%s -[:%s]-> %s/%s",
            source_label,
            source_name,
            relation_type,
            target_label,
            target_name,
        )
        return GraphDeletion(relationships=counts["relationships_deleted"])
