"""MySQL 客户端。

进程内小连接池：管理端一次请求往往要做鉴权 + 读写流程表 + 写审计，
每次都新建 TCP 连接会把这些往返叠加成明显延迟。池按连接数上限复用空闲连接，
取用时 ping 一次，断线自动重建，行为对调用方保持不变。

事务边界由 with 块负责：成功提交，异常回滚。
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from queue import Empty, Queue
from typing import Iterator

import pymysql
from pymysql.cursors import DictCursor

from app.config import MySQLConfig

logger = logging.getLogger(__name__)


class MySQLClient:
    def __init__(self, config: MySQLConfig, pool_size: int = 4) -> None:
        self._config = config
        self._pool: Queue = Queue(maxsize=max(1, int(pool_size)))
        self._created = 0
        self._closed = False

    @property
    def configured(self) -> bool:
        return self._config.configured

    @property
    def connections_created(self) -> int:
        """累计新建连接数，用于验证池是否真的在复用。"""
        return self._created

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
        """释放池内空闲连接；之后取用会重新建立连接。"""
        self._closed = True
        while True:
            try:
                connection = self._pool.get_nowait()
            except Empty:
                break
            try:
                connection.close()
            except Exception:
                logger.debug("关闭 MySQL 连接时出错", exc_info=True)

    def _connect(self):
        self._created += 1
        return pymysql.connect(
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

    @contextmanager
    def _session(self) -> Iterator[DictCursor]:
        from_pool = True
        try:
            connection = self._pool.get_nowait()
        except Empty:
            from_pool = False
            connection = self._connect()

        try:
            if not from_pool:
                pass  # 刚建立的连接无需探活
            elif self._closed:
                connection.close()
                connection = self._connect()
            else:
                try:
                    connection.ping()
                except Exception:
                    logger.warning("MySQL 连接失效，重建连接")
                    try:
                        connection.close()
                    except Exception:
                        pass
                    connection = self._connect()

            with connection.cursor() as cursor:
                yield cursor
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except Exception:
                logger.debug("MySQL 回滚失败", exc_info=True)
            raise
        finally:
            if self._closed:
                try:
                    connection.close()
                except Exception:
                    logger.debug("关闭 MySQL 连接时出错", exc_info=True)
            else:
                self._pool.put(connection)
