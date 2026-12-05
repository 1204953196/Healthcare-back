"""管理端专用的 Neo4j 写客户端。

consultation 的 Neo4jClient 刻意只有只读方法，这里不改动它：
写能力单独放在 management 上下文，咨询侧「问题不会变成写操作」的约束保持成立。

Cypher 全部由本上下文构造：标签与关系类型来自白名单，业务值只走参数，
不提供任何让调用方传原始 Cypher 的入口（需求 12.7 / 13.1）。
"""
from __future__ import annotations

import logging

from neo4j import Driver, GraphDatabase

from app.config import Neo4jConfig

logger = logging.getLogger(__name__)


class ManagementNeo4jClient:
    def __init__(self, config: Neo4jConfig) -> None:
        self._config = config
        self._driver: Driver | None = None

    @property
    def configured(self) -> bool:
        return self._config.configured

    def execute(self, cypher: str, params: dict | None = None) -> int:
        """执行一条内部构造的写语句，返回受影响的关系数。"""
        with self._get_driver().session(database=self._config.database) as session:
            summary = session.run(cypher, params or {}).consume()
            return summary.counters.relationships_created

    def write(self, cypher: str, params: dict | None = None) -> dict[str, int]:
        """执行一条内部构造的写语句，返回节点 / 关系的实际增删数。

        图谱维护需要向界面报告「删掉了一条边还是连带删了多条边」，
        只返回 relationships_created 不够用，因此单独开一个计数入口。
        """
        with self._get_driver().session(database=self._config.database) as session:
            counters = session.run(cypher, params or {}).consume().counters
            return {
                "nodes_created": counters.nodes_created,
                "nodes_deleted": counters.nodes_deleted,
                "relationships_created": counters.relationships_created,
                "relationships_deleted": counters.relationships_deleted,
                "properties_set": counters.properties_set,
            }

    def exists(self, cypher: str, params: dict | None = None) -> bool:
        """执行内部构造的只读存在性查询；不开放原始 Cypher 给调用方。"""
        with self._get_driver().session(database=self._config.database) as session:
            return session.run(cypher, params or {}).single() is not None

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    def _get_driver(self) -> Driver:
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self._config.uri,
                auth=(self._config.user, self._config.password),
                connection_timeout=5,
                max_connection_lifetime=1800,
            )
        return self._driver
