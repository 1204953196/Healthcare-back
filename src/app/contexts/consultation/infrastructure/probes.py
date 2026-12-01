"""依赖探针。

把「某个外部依赖现在能不能用」收敛成统一形状，健康检查用例只认这个形状。
任何异常都在这里被转成一句简短说明——接口响应里绝不会出现堆栈。
"""

from __future__ import annotations

import logging

import pymysql
from neo4j.exceptions import Neo4jError, ServiceUnavailable
from redis.exceptions import AuthenticationError, RedisError

from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient
from app.contexts.consultation.infrastructure.redis_client import RedisClient

logger = logging.getLogger(__name__)


def _reason(exc: Exception) -> str:
    """把技术异常翻译成一句话，只用于运维排查，不暴露细节。"""
    # 认证失败要单独说，否则排查时只能看到「服务不可用」，
    # 会误以为是 Redis 没启动，实际是密码没配。
    # 放在最前：redis 的 AuthenticationError 继承自它自己的 ConnectionError，
    # 顺序放错就会被下一条吞掉。
    if isinstance(exc, AuthenticationError):
        return "认证失败，请检查 REDIS_PASSWORD 是否已配置"
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "连接超时或被拒绝"
    if isinstance(exc, ServiceUnavailable):
        return "图数据库不可用"
    if isinstance(exc, Neo4jError):
        return "图数据库查询失败"
    if isinstance(exc, pymysql.err.OperationalError):
        return "数据库连接失败"
    if isinstance(exc, RedisError):
        return "缓存服务不可用"
    return "依赖不可用"


class Neo4jProbe:
    name = "知识图谱(Neo4j)"

    def __init__(self, client: Neo4jClient) -> None:
        self._client = client

    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("Neo4j 探活失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))


class MySQLProbe:
    name = "问答记录库(MySQL)"

    def __init__(self, client: MySQLClient) -> None:
        self._client = client

    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("MySQL 探活失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))


class RedisProbe:
    name = "缓存(Redis)"

    def __init__(self, client: RedisClient) -> None:
        self._client = client

    def check(self) -> DependencyStatus:
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("Redis 探活失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))
