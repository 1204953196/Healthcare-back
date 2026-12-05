"""Neo4j 图谱实况读取适配器。

只复用咨询侧的只读客户端；Cypher 全部在这里内部构造，外界只能传数值上限，
不能传入任意查询语句（需求 12.7 / 13.1）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, time as datetime_time, timedelta
from typing import Any

from app.config import Neo4jConfig
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient
from app.contexts.management.domain.model.graph import (
    GraphNode,
    GraphNodePage,
    GraphRelation,
    GraphRelationPage,
    GraphRelationType,
    GraphSnapshot,
)
from app.contexts.management.domain.model.knowledge import LABELS
from app.contexts.management.domain.model.ontology import (
    OntologyRegistry,
    get_default_registry,
)
from app.shared.errors import KnowledgeSourceUnavailableError

logger = logging.getLogger(__name__)

_NODE_FILTER = "WHERE any(label IN labels(n) WHERE label IN $labels)"
# 默认标签集合，仅用于没有注入注册表的旧调用方；装配时会传入注册表，
# 后者包含后台新增的实体类型（TC-074）。
_NODE_PARAMS = {"labels": list(LABELS)}

_NODES_CYPHER = f"""
MATCH (n)
{_NODE_FILTER}
AND ($label = '' OR $label IN labels(n))
AND ($keyword = '' OR toLower(coalesce(toString(n.name), '')) CONTAINS toLower($keyword))
RETURN elementId(n) AS id,
       labels(n) AS labels,
       coalesce(toString(n.name), '') AS name,
       properties(n) AS properties
ORDER BY head(labels(n)), coalesce(toString(n.name), '')
SKIP $offset LIMIT $limit
"""

_NODE_COUNT_CYPHER = f"""
MATCH (n)
{_NODE_FILTER}
AND ($label = '' OR $label IN labels(n))
AND ($keyword = '' OR toLower(coalesce(toString(n.name), '')) CONTAINS toLower($keyword))
RETURN count(n) AS total
"""

# 关系类型完全由 Neo4j 决定：这里只统计，不做本体白名单过滤，避免遗漏库里真实存在的名字。
_RELATION_TYPES_CYPHER = """
MATCH ()-[r]->()
RETURN type(r) AS type, count(r) AS total
ORDER BY type(r)
"""

# 按单个类型取样，关系类型名用参数传入，避免拼接外部输入进 Cypher。
_RELATIONS_CYPHER = """
MATCH (a)-[r]->(b)
WHERE type(r) = $relation_type
RETURN elementId(r) AS id,
       type(r) AS type,
       elementId(a) AS source_id,
       labels(a) AS source_labels,
       coalesce(toString(a.name), elementId(a)) AS source_name,
       elementId(b) AS target_id,
       labels(b) AS target_labels,
       coalesce(toString(b.name), elementId(b)) AS target_name,
       properties(r) AS properties
ORDER BY source_name, target_name
LIMIT $per_type_limit
"""

_RELATION_FILTER = """
WHERE ($relation_type = '' OR type(r) = $relation_type)
  AND ($source_name = '' OR coalesce(toString(a.name), '') = $source_name)
  AND ($target_name = '' OR coalesce(toString(b.name), '') = $target_name)
  AND (
    $keyword = ''
    OR toLower(coalesce(toString(a.name), '')) CONTAINS toLower($keyword)
    OR toLower(coalesce(toString(b.name), '')) CONTAINS toLower($keyword)
  )
"""

_RELATIONS_PAGE_CYPHER = f"""
MATCH (a)-[r]->(b)
{_RELATION_FILTER}
RETURN elementId(r) AS id,
       type(r) AS type,
       elementId(a) AS source_id,
       labels(a) AS source_labels,
       coalesce(toString(a.name), elementId(a)) AS source_name,
       elementId(b) AS target_id,
       labels(b) AS target_labels,
       coalesce(toString(b.name), elementId(b)) AS target_name,
       properties(r) AS properties
ORDER BY type(r), source_name, target_name
SKIP $offset LIMIT $limit
"""

_RELATION_COUNT_CYPHER = f"""
MATCH (a)-[r]->(b)
{_RELATION_FILTER}
RETURN count(r) AS total
"""

# 管理端按 elementId 精确读取单条记录：用于删除/改类型前的取数与存在性校验。
_NODE_BY_ID_CYPHER = """
MATCH (n)
WHERE elementId(n) = $id
RETURN elementId(n) AS id,
       labels(n) AS labels,
       coalesce(toString(n.name), '') AS name,
       properties(n) AS properties
"""

_RELATION_BY_ID_CYPHER = """
MATCH (a)-[r]->(b)
WHERE elementId(r) = $id
RETURN elementId(r) AS id,
       type(r) AS type,
       elementId(a) AS source_id,
       labels(a) AS source_labels,
       coalesce(toString(a.name), elementId(a)) AS source_name,
       elementId(b) AS target_id,
       labels(b) AS target_labels,
       coalesce(toString(b.name), elementId(b)) AS target_name,
       properties(r) AS properties
"""


def _to_plain(value: Any) -> Any:
    """把 Neo4j 的时间类型转成 JSON 可序列化的值。"""
    if isinstance(value, (datetime, date, datetime_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_plain(item) for item in value]
    return value


def _primary_label(labels: Any) -> str:
    values = [str(label) for label in labels] if labels else []
    for label in LABELS:
        if label in values:
            return label
    return values[0] if values else ""


class Neo4jGraphReader:
    """图谱实况读取实现：节点、关系、关系类型清单。"""

    def __init__(
        self,
        client: Neo4jClient | Neo4jConfig,
        relation_types_ttl_seconds: float = 120.0,
        registry: OntologyRegistry | None = None,
    ) -> None:
        # 生产装配传入的是已经建好的只读客户端；测试可以直接传配置。
        self._client = client if isinstance(client, Neo4jClient) else Neo4jClient(client)
        self._registry = registry
        self._relation_types_ttl = max(0.0, float(relation_types_ttl_seconds))
        self._relation_types_cache: tuple[GraphRelationType, ...] | None = None
        self._relation_types_loaded_at = 0.0
        self._lock = threading.Lock()

    def snapshot(self, node_limit: int = 2000, relation_limit: int = 5000) -> GraphSnapshot:
        try:
            nodes = self.list_nodes(limit=max(1, node_limit))
            types = self.list_relation_types()
            per_type_limit = max(1, relation_limit // max(1, len(types)))
            relations: list[GraphRelation] = []
            loaded: dict[str, int] = {}
            for item in types:
                rows = self._client.run(
                    _RELATIONS_CYPHER,
                    {
                        "relation_type": item.type,
                        "per_type_limit": per_type_limit,
                    },
                )
                parsed = [self._to_relation(row) for row in rows]
                relations.extend(parsed)
                loaded[item.type] = len(parsed)
            return GraphSnapshot(
                total_nodes=nodes.total,
                total_relations=sum(item.total for item in types),
                nodes=nodes.items,
                relations=tuple(relations),
                relation_types=tuple(
                    GraphRelationType(
                        type=item.type,
                        total=item.total,
                        loaded=loaded.get(item.type, 0),
                    )
                    for item in types
                ),
            )
        except Exception as exc:
            logger.exception("图谱实况读取失败")
            raise KnowledgeSourceUnavailableError() from exc

    def list_relation_types(self) -> tuple[GraphRelationType, ...]:
        now = time.monotonic()
        with self._lock:
            if (
                self._relation_types_cache is not None
                and now - self._relation_types_loaded_at < self._relation_types_ttl
            ):
                return self._relation_types_cache
            try:
                rows = self._client.run(_RELATION_TYPES_CYPHER)
            except Exception as exc:
                logger.exception("图谱实况读取失败")
                raise KnowledgeSourceUnavailableError() from exc
            types = tuple(
                GraphRelationType(
                    type=str(row.get("type") or ""),
                    total=int(row.get("total") or 0),
                )
                for row in rows
            )
            self._relation_types_cache = types
            self._relation_types_loaded_at = now
            return types

    def invalidate_relation_types(self) -> None:
        with self._lock:
            self._relation_types_cache = None
            self._relation_types_loaded_at = 0.0

    def _node_labels(self) -> list[str]:
        """允许出现在图谱实况里的标签集合（含后台注册的扩展类型）。"""
        registry = self._registry or get_default_registry()
        return list(registry.labels())

    def list_nodes(
        self,
        offset: int = 0,
        limit: int = 20,
        keyword: str = "",
        label: str = "",
    ) -> GraphNodePage:
        params = {
            "labels": self._node_labels(),
            "offset": max(0, offset),
            "limit": max(1, limit),
            "keyword": keyword.strip(),
            "label": label.strip(),
        }
        try:
            total_row = self._client.single(_NODE_COUNT_CYPHER, params) or {}
            rows = self._client.run(_NODES_CYPHER, params)
            return GraphNodePage(
                total=int(total_row.get("total") or 0),
                items=tuple(self._to_node(row) for row in rows),
            )
        except Exception as exc:
            logger.exception("图谱实况读取失败")
            raise KnowledgeSourceUnavailableError() from exc

    def list_relations(
        self,
        offset: int = 0,
        limit: int = 20,
        relation_type: str = "",
        keyword: str = "",
        source_name: str = "",
        target_name: str = "",
    ) -> GraphRelationPage:
        params = {
            "offset": max(0, offset),
            "limit": max(1, limit),
            "relation_type": relation_type.strip(),
            "keyword": keyword.strip(),
            "source_name": source_name.strip(),
            "target_name": target_name.strip(),
        }
        try:
            total_row = self._client.single(_RELATION_COUNT_CYPHER, params) or {}
            rows = self._client.run(_RELATIONS_PAGE_CYPHER, params)
            return GraphRelationPage(
                total=int(total_row.get("total") or 0),
                items=tuple(self._to_relation(row) for row in rows),
            )
        except Exception as exc:
            logger.exception("图谱实况读取失败")
            raise KnowledgeSourceUnavailableError() from exc

    def find_node(self, node_id: str) -> GraphNode | None:
        if not node_id.strip():
            return None
        try:
            row = self._client.single(_NODE_BY_ID_CYPHER, {"id": node_id})
        except Exception as exc:
            logger.exception("图谱节点读取失败")
            raise KnowledgeSourceUnavailableError() from exc
        return self._to_node(row) if row else None

    def find_relation(self, relation_id: str) -> GraphRelation | None:
        if not relation_id.strip():
            return None
        try:
            row = self._client.single(_RELATION_BY_ID_CYPHER, {"id": relation_id})
        except Exception as exc:
            logger.exception("图谱关系读取失败")
            raise KnowledgeSourceUnavailableError() from exc
        return self._to_relation(row) if row else None

    def _to_node(self, row: dict[str, Any]) -> GraphNode:
        labels = tuple(str(label) for label in (row.get("labels") or ()))
        return GraphNode(
            id=str(row.get("id") or ""),
            label=_primary_label(labels),
            labels=labels,
            name=str(row.get("name") or ""),
            properties=_to_plain(dict(row.get("properties") or {})),
        )

    def _to_relation(self, row: dict[str, Any]) -> GraphRelation:
        source_labels = tuple(str(label) for label in (row.get("source_labels") or ()))
        target_labels = tuple(str(label) for label in (row.get("target_labels") or ()))
        return GraphRelation(
            id=str(row.get("id") or ""),
            type=str(row.get("type") or ""),
            source_id=str(row.get("source_id") or ""),
            source_label=_primary_label(source_labels),
            source_name=str(row.get("source_name") or ""),
            target_id=str(row.get("target_id") or ""),
            target_label=_primary_label(target_labels),
            target_name=str(row.get("target_name") or ""),
            properties=_to_plain(dict(row.get("properties") or {})),
        )
