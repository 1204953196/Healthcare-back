"""MySQL 客户端。

进程内小连接池：管理端一次请求往往要做鉴权 + 读写流程表 + 写审计，
每次都新建 TCP 连接会把这些往返叠加成明显延迟。池按连接数上限复用空闲连接，
取用时 ping 一次，断线自动重建，行为对调用方保持不变。

并发约束（重要）：池容量与「同时在用的连接数」必须由同一个上界管住。
早先只用 `Queue(maxsize=4)` 做容量，池空瞬间的并发请求会各自新建连接
（12 个并发就是 12 条连接），归还时多出来的 put 会**永久阻塞**——那些请求
就挂在那里，且每挂一个就永久占掉一个 FastAPI 工作线程。表现是对话列表 /
会话详情 / 健康检查时快时慢：快的时候几毫秒，慢的时候几十秒到几分钟。
现在用 `BoundedSemaphore` 把并发借出数卡在 pool_size 以内，归还改用
`put_nowait`：容量永远够用，任何情况下都不阻塞。

事务边界由 with 块负责：成功提交，异常回滚。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from queue import Empty, Full, Queue
from threading import BoundedSemaphore
from typing import Iterator

import pymysql
from pymysql.cursors import DictCursor

from app.config import MySQLConfig

logger = logging.getLogger(__name__)

# 默认池容量。接口层是同步函数，跑在 FastAPI 的线程池里（默认 40 个线程），
# 池太小会让「查看会话」这类多个小查询排长队；8 条连接足以覆盖单机并发，
# 又不会把 MySQL 的 max_connections 吃满。
DEFAULT_POOL_SIZE = 8
# 等待空闲连接的上限。超过就明确失败，不让请求无限期挂着。
DEFAULT_ACQUIRE_TIMEOUT = 15.0


class MySQLClient:
    def __init__(
        self,
        config: MySQLConfig,
        pool_size: int = DEFAULT_POOL_SIZE,
        acquire_timeout: float = DEFAULT_ACQUIRE_TIMEOUT,
    ) -> None:
        self._config = config
        self._pool_size = max(1, int(pool_size))
        self._pool: Queue = Queue(maxsize=self._pool_size)
        # 并发闸门：同时在用的连接数不超过池容量，保证归还时一定有位置可放
        self._slots = BoundedSemaphore(self._pool_size)
        self._acquire_timeout = max(0.0, float(acquire_timeout))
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

    @contextmanager
    def transaction(self) -> Iterator[DictCursor]:
        """把多条写入放进同一事务：成功提交，异常回滚。"""
        with self._session() as cursor:
            yield cursor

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
            self._close_quietly(connection)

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

    # ------------------------------------------------------------------ 池
    def _acquire_slot(self) -> None:
        """等一个并发名额。超时抛 TimeoutError，让调用方拿到明确错误。"""
        if self._acquire_timeout <= 0:
            acquired = self._slots.acquire()
        else:
            acquired = self._slots.acquire(timeout=self._acquire_timeout)
        if not acquired:
            raise TimeoutError("等待数据库连接超时，请稍后重试")

    def _checkout(self):
        """取一条可用连接：优先复用池内空闲连接，失效则重建。"""
        try:
            connection = self._pool.get_nowait()
        except Empty:
            return self._connect()

        if self._closed:
            self._close_quietly(connection)
            return self._connect()

        try:
            # ping(reconnect=True)：服务端把空闲连接断掉后自动重连
            connection.ping()
        except Exception:
            logger.warning("MySQL 连接失效，重建连接")
            self._close_quietly(connection)
            return self._connect()
        return connection

    def _checkin(self, connection) -> None:
        """归还连接。永不阻塞：放不进池就关掉，绝不把工作线程堵在 put 上。"""
        if connection is None:
            return
        if self._closed:
            self._close_quietly(connection)
            return
        try:
            self._pool.put_nowait(connection)
        except Full:
            # 并发闸门保证不会走到这里；真出现也只丢弃这条连接
            logger.warning("MySQL 连接池已满，关闭多余连接")
            self._close_quietly(connection)

    @staticmethod
    def _close_quietly(connection) -> None:
        try:
            connection.close()
        except Exception:
            logger.debug("关闭 MySQL 连接时出错", exc_info=True)

    @contextmanager
    def _session(self) -> Iterator[DictCursor]:
        self._acquire_slot()
        connection = None
        try:
            connection = self._checkout()
            with connection.cursor() as cursor:
                yield cursor
            connection.commit()
        except Exception:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    logger.debug("MySQL 回滚失败", exc_info=True)
            raise
        finally:
            self._checkin(connection)
            self._slots.release()
