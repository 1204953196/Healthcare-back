"""MySQL 客户端。

每次调用开一个短连接，用完即关。对这个查询量级（咨询人员手工提问）
连接池是过度设计，等真的不够用再换。

事务边界由 with 块负责：成功提交，异常回滚。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

import pymysql
from pymysql.cursors import DictCursor

from app.config import MySQLConfig

logger = logging.getLogger(__name__)


class MySQLClient:
    def __init__(self, config: MySQLConfig) -> None:
        self._config = config

    @property
    def configured(self) -> bool:
        return self._config.configured

    def query(self, sql: str, params: tuple | dict | None = None) -> list[dict]:
        """查多行。"""
        with self._session() as cursor:
            cursor.execute(sql, params or ())
            return list(cursor.fetchall())

    def query_one(self, sql: str, params: tuple | dict | None = None) -> dict | None:
        """查一行。"""
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple | dict | None = None) -> int:
        """写入/更新，返回影响行数。"""
        with self._session() as cursor:
            return cursor.execute(sql, params or ())

    def ping(self) -> None:
        self.query("SELECT 1 AS ok")

    def close(self) -> None:
        """短连接模式下没有常驻资源，留这个方法是给上层统一收尾用的。"""
        return None

    @contextmanager
    def _session(self) -> Iterator[DictCursor]:
        connection = pymysql.connect(
            host=self._config.host,
            port=self._config.port,
            user=self._config.user,
            password=self._config.password,
            database=self._config.database,
            charset="utf8mb4",
            cursorclass=DictCursor,
            connect_timeout=5,
            read_timeout=10,
            write_timeout=10,
            autocommit=False,
        )
        try:
            with connection.cursor() as cursor:
                yield cursor
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
