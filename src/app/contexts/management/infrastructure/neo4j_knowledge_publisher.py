"""Neo4j 知识发布适配器：变更单 → 图谱。

图谱是结构化知识的唯一事实源；MySQL 里的变更单只是流程记录。
发布用 MERGE 保证幂等；撤回只删当前节点与它的边，关系目标节点保留。
"""
from __future__ import annotations

import logging

from app.contexts.management.domain.model.knowledge import (
    DISEASE_PROPERTIES,
    LABELS,
    RELATION_TARGETS,
    Relation,
)
from app.contexts.management.domain.port.knowledge import KnowledgePublisher
from app.contexts.management.infrastructure.management_neo4j_client import ManagementNeo4jClient

logger = logging.getLogger(__name__)


class Neo4jKnowledgePublisher(KnowledgePublisher):
    def __init__(self, client: ManagementNeo4jClient) -> None:
        self._client = client

    def publish(
        self,
        label: str,
        name: str,
        properties: dict[str, str],
        relations: list[Relation],
    ) -> None:
        if label not in LABELS:
            raise ValueError("节点标签不在白名单内")

        # 标识符只能来自常量；业务值全部参数化。
        # 属性要给全白名单字段：本次没填的字段用空串覆盖，避免旧值残留。
        allowed_properties = DISEASE_PROPERTIES if label == "Disease" else ("desc",)
        full_properties = {key: properties.get(key, "") for key in allowed_properties}
        cypher = f"MERGE (n:{label} {{name: $name}}) SET n += $properties"
        self._client.execute(cypher, {"name": name, "properties": full_properties})

        # 关系也以本次提交为准：先清掉同类型的旧边，再按白名单重建。
        clear_cypher = (
            f"MATCH (a:{label} {{name: $name}})-[r]->() "
            "WHERE type(r) IN $types DELETE r"
        )
        self._client.execute(
            clear_cypher, {"name": name, "types": list(RELATION_TARGETS)}
        )

        count = 0
        for relation in relations:
            target_label = RELATION_TARGETS.get(relation.type)
            if target_label is None or target_label != relation.target_label:
                raise ValueError("关系类型或目标标签不在白名单内")
            edge_cypher = (
                f"MATCH (a:{label} {{name: $name}}) "
                f"MERGE (b:{target_label} {{name: $target_name}}) "
                f"MERGE (a)-[:{relation.type}]->(b)"
            )
            count += self._client.execute(
                edge_cypher, {"name": name, "target_name": relation.target_name}
            )
        logger.info("知识已发布到图谱：%s/%s，关系 %s 条", label, name, count)

    def unpublish(self, label: str, name: str) -> None:
        if label not in LABELS:
            raise ValueError("节点标签不在白名单内")
        cypher = f"MATCH (n:{label} {{name: $name}}) DETACH DELETE n"
        self._client.execute(cypher, {"name": name})
        logger.info("知识已从图谱撤回：%s/%s", label, name)
