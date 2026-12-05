"""Neo4j 关系发布适配器：一条变更单只管理一条边。

与旧实现不同，发布关系不会再删除源节点的其他出边——那是节点模块拆分前的耦合行为。
标识符来自白名单，业务值只作为参数传入（需求 12.7 / 13.1）。
"""
from __future__ import annotations

import logging

from app.contexts.management.domain.model.knowledge import RELATION_SCHEMAS
from app.contexts.management.domain.model.relation_change import RelationChange
from app.contexts.management.domain.port.relation import RelationPublisher
from app.contexts.management.infrastructure.management_neo4j_client import ManagementNeo4jClient

logger = logging.getLogger(__name__)


class Neo4jRelationPublisher(RelationPublisher):
    def __init__(self, client: ManagementNeo4jClient) -> None:
        self._client = client

    @staticmethod
    def _identifiers(change: RelationChange) -> tuple[str, str]:
        schema = RELATION_SCHEMAS.get(change.type)
        if schema is None:
            raise ValueError("关系类型不在本体白名单内")
        if change.source.label not in schema.source_labels:
            raise ValueError("源节点标签与关系类型不匹配")
        if change.target.label != schema.target_label:
            raise ValueError("关系目标标签与类型不匹配")
        return change.source.label, schema.target_label

    def publish(self, change: RelationChange) -> None:
        source_label, target_label = self._identifiers(change)
        cypher = (
            f"MATCH (a:{source_label} {{name: $source_name}}) "
            f"MATCH (b:{target_label} {{name: $target_name}}) "
            f"MERGE (a)-[:{change.type}]->(b)"
        )
        self._client.execute(
            cypher,
            {"source_name": change.source.name, "target_name": change.target.name},
        )
        logger.info(
            "关系已发布到图谱：%s/%s -[:%s]-> %s/%s",
            source_label,
            change.source.name,
            change.type,
            target_label,
            change.target.name,
        )

    def unpublish(self, change: RelationChange) -> None:
        source_label, target_label = self._identifiers(change)
        cypher = (
            f"MATCH (a:{source_label} {{name: $source_name}})"
            f"-[r:{change.type}]->"
            f"(b:{target_label} {{name: $target_name}}) DELETE r"
        )
        self._client.execute(
            cypher,
            {"source_name": change.source.name, "target_name": change.target.name},
        )
        logger.info(
            "关系已从图谱撤回：%s/%s -[:%s]-> %s/%s",
            source_label,
            change.source.name,
            change.type,
            target_label,
            change.target.name,
        )
