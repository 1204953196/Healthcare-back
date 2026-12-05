"""NodeLookup 的 Neo4j 实现：关系发布前的端点存在性校验。"""
from __future__ import annotations

from app.contexts.management.domain.model.knowledge import NodeRef
from app.contexts.management.domain.model.ontology import OntologyRegistry, get_default_registry
from app.contexts.management.domain.port.node import NodeLookup
from app.contexts.management.infrastructure.management_neo4j_client import ManagementNeo4jClient


class Neo4jNodeLookup(NodeLookup):
    def __init__(
        self, client: ManagementNeo4jClient, registry: OntologyRegistry | None = None
    ) -> None:
        self._client = client
        self._registry = registry or get_default_registry()

    def exists(self, ref: NodeRef) -> bool:
        if not self._registry.has(ref.label):
            return False
        cypher = f"MATCH (n:{ref.label} {{name: $name}}) RETURN n LIMIT 1"
        return self._client.exists(cypher, {"name": ref.name})
