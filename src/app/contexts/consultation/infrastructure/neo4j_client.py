"""Neo4j 客户端。

只管连接和发 Cypher，不含任何业务判断。业务语义留给 neo4j_knowledge 那个适配器。
"""

from __future__ import annotations

import logging

from neo4j import Driver, GraphDatabase

from app.config import Neo4jConfig

logger = logging.getLogger(__name__)


class Neo4jClient:
    def __init__(self, config: Neo4jConfig) -> None:
        self._config = config
        self._driver: Driver | None = None

    @property
    def configured(self) -> bool:
        """有没有配好密码。没配就当这个依赖不存在，调用方据此降级。"""
        return self._config.configured

    def run(self, cypher: str, params: dict | None = None) -> list[dict]:
        """执行只读查询，返回记录列表。

        注意：本系统所有图谱访问都是只读的（需求 13.2），
        所以这里不提供写接口，从入口上就堵死了「问题被转成写操作」的可能。
        """
        with self._get_driver().session(database=self._config.database) as session:
            return [record.data() for record in session.run(cypher, params or {})]

    def single(self, cypher: str, params: dict | None = None) -> dict | None:
        records = self.run(cypher, params)
        return records[0] if records else None

    def ping(self) -> None:
        """探活。失败直接抛异常，由探针统一兜住。"""
        self.run("RETURN 1 AS ok")

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    def _get_driver(self) -> Driver:
        """懒创建驱动：进程启动时不连库，第一次用到才连。

        这样即使 Neo4j 没起来，FastAPI 也能正常启动并提供 /health。
        """
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self._config.uri,
                auth=(self._config.user, self._config.password),
                connection_timeout=5,
                max_connection_lifetime=1800,
            )
            logger.debug("Neo4j 驱动已创建：%s / %s", self._config.uri, self._config.database)
        return self._driver
