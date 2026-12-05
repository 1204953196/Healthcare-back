"""日志。

一个格式、一个入口。所有模块统一 `logging.getLogger(__name__)`，
由这里在启动时配置根 logger。

除了 stdout，还保留一份**有界**的进程内环形缓冲，供管理端「运行日志」查询。
不写文件、不引入外部依赖：日志是排查辅助，不能因为日志系统故障拖垮问答。
"""

from __future__ import annotations

import logging
import sys
import threading
from collections import deque
from datetime import datetime

LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# 环形缓冲容量。太大占内存，太小排查时看不到上下文；1000 条约几百 KB。
RING_BUFFER_SIZE = 1000

_RING: deque[dict] = deque(maxlen=RING_BUFFER_SIZE)
_RING_LOCK = threading.Lock()
_RING_HANDLER: "RingBufferHandler | None" = None

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class RingBufferHandler(logging.Handler):
    """把日志记录追加到进程内有界队列，最新一条在队尾。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        item = {
            "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": message[:4000],
            "has_exception": bool(record.exc_info),
        }
        try:
            with _RING_LOCK:
                _RING.append(item)
        except Exception:
            # 日志处理器自己不能抛异常，否则会递归刷屏
            pass


def setup_logging(level: str = "INFO") -> None:
    """配置根 logger。重复调用不会叠加 handler。"""
    global _RING_HANDLER
    root = logging.getLogger()
    root.setLevel(level)

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
    root.addHandler(handler)

    if _RING_HANDLER is not None:
        _RING_HANDLER.close()
    _RING_HANDLER = RingBufferHandler()
    _RING_HANDLER.setLevel(logging.DEBUG)
    root.addHandler(_RING_HANDLER)

    # 第三方库的噪音调低，避免 DEBUG 级别下刷屏
    for noisy in ("neo4j", "pymysql", "urllib3", "httpx"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, logging.getLogger().level))


def query_logs(
    *,
    level: str = "",
    keyword: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """按最低级别 / 关键词查询环形缓冲，返回 {total, items}，最新在前。"""
    with _RING_LOCK:
        snapshot = list(_RING)

    minimum = _LEVELS.get((level or "").strip().upper())
    needle = (keyword or "").strip().lower()
    filtered: list[dict] = []
    for item in reversed(snapshot):
        if minimum is not None and _LEVELS.get(item["level"], 0) < minimum:
            continue
        if needle and not (
            needle in item["logger"].lower() or needle in item["message"].lower()
        ):
            continue
        filtered.append(item)

    total = len(filtered)
    safe_limit = max(1, min(int(limit), 200))
    start = max(0, int(offset))
    return {"total": total, "items": filtered[start:start + safe_limit]}


def clear_logs() -> int:
    """清空环形缓冲，返回清掉的条数。"""
    with _RING_LOCK:
        count = len(_RING)
        _RING.clear()
    return count


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
