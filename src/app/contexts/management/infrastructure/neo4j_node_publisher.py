"""Neo4j 节点发布适配器：只写节点，不碰任何边。

节点归节点管理子模块所有；关系由关系管理子模块的发布器负责。
撤回节点时 Neo4j 的 DETACH DELETE 会连带删除 incident 边，这是图谱存储层的级联语义；
关系变更单本身不会被偷偷改写，关系下次发布时由 NodeLookup 重新校验端点。
"""
from __future__ import annotations

import logging

from app.contexts.management.domain.model.knowledge import allowed_properties
from app.contexts.management.domain.model.node_change import NodeChange
from app.contexts.management.domain.model.ontology import OntologyRegistry, get_default_registry
from app.contexts.management.domain.port.node import NodePublisher
from app.contexts.management.infrastructure.management_neo4j_client import ManagementNeo4jClient

logger = logging.getLogger(__name__)


class Neo4jNodePublisher(NodePublisher):
    def __init__(
        self, client: ManagementNeo4jClient, registry: OntologyRegistry | None = None
    ) -> None:
        self._client = client
        self._registry = registry or get_default_registry()

    def publish(self, node: NodeChange) -> None:
        if not self._registry.has(node.label):
            raise ValueError("节点标签不在白名单内")

        # 标识符只能来自常量；业务值全部参数化。
        # 属性要给全白名单字段：本次没填的字段用空串覆盖，避免旧值残留。
        full_properties = {
            key: node.properties.get(key, "")
            for key in allowed_properties(node.label, self._registry)
        }
        cypher = f"MERGE (n:{node.label} {{name: $name}}) SET n += $properties"
        self._client.execute(cypher, {"name": node.name, "properties": full_properties})
        logger.info("节点已发布到图谱：%s/%s", node.label, node.name)

    def unpublish(self, node: NodeChange) -> None:
        if not self._registry.has(node.label):
            raise ValueError("节点标签不在白名单内")
        cypher = f"MATCH (n:{node.label} {{name: $name}}) DETACH DELETE n"
        self._client.execute(cypher, {"name": node.name})
        logger.info("节点已从图谱撤回：%s/%s", node.label, node.name)
