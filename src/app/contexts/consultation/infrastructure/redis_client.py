"""Redis 客户端。

需求 12.4 说得很清楚：缓存挂了问答也要能跑。
所以这里所有方法都把异常吞掉、只记一条 warning，绝不让缓存故障往上冒。

但「只记 warning」还不够：Redis 不可用时，每个请求都会连一次、失败一次、
打一条日志，日志很快就被刷满，真正的问题反而看不见。所以失败后进入冷却期，
期间直接当作没缓存，不再重试也不再打日志。健康检查走 ping()，不受冷却影响，
这样缓存恢复了能立刻被发现。
"""

from __future__ import annotations

import logging
import time

import redis

from app.config import RedisConfig

logger = logging.getLogger(__name__)

# 连接失败后的冷却时间。够短能及时恢复，够长不至于刷屏
COOLDOWN_SECONDS = 30.0


class RedisClient:
    def __init__(self, config: RedisConfig) -> None:
        self._config = config
        self._client: redis.Redis | None = None
        self._unavailable_until = 0.0

    @property
    def client(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.Redis(
                host=self._config.host,
                port=self._config.port,
                db=self._config.db,
                password=self._config.password or None,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
        return self._client

    def get(self, key: str) -> str | None:
        if not self._usable():
            return None
        try:
            return self.client.get(key)
        except Exception as exc:  # 缓存故障不应影响问答
            self._mark_unavailable(exc, "读取")
            return None

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        if not self._usable():
            return
        try:
            self.client.setex(key, ttl_seconds, value)
        except Exception as exc:
            self._mark_unavailable(exc, "写入")

    def ping(self) -> None:
        """探活。故意不吞异常，也不受冷却影响——健康检查要的是真实状态。"""
        self.client.ping()

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # ------------------------------------------------------------------ 内部
    def _usable(self) -> bool:
        return time.monotonic() >= self._unavailable_until

    def _mark_unavailable(self, exc: Exception, action: str) -> None:
        first_time = self._usable()
        self._unavailable_until = time.monotonic() + COOLDOWN_SECONDS
        if first_time:
            # 只在刚断开时提醒一次，冷却期内不再重复
            logger.warning(
                "Redis %s失败，%.0f 秒内跳过缓存（问答不受影响）：%s",
                action,
                COOLDOWN_SECONDS,
                type(exc).__name__,
            )
