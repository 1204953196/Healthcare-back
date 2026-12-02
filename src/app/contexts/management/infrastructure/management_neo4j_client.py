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
            return summary.counters().relationships_created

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
