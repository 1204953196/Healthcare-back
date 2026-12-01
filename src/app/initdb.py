"""初始化数据库：建库、建表。

用法：

    $env:PYTHONPATH = "src"
    python -m app.initdb

为什么单独做一个命令，而不是启动时自动建：
    DDL 是需要人知情并担责的操作，不该藏在服务启动里。
    「启动时静默建表」在生产环境是危险的——指向了错误的库也会照样建出来。

命令是幂等的，反复执行不会动已有数据。
"""

from __future__ import annotations

import logging
import sys

import pymysql
from pymysql.cursors import DictCursor

from app.config import PROJECT_ROOT, build_settings
from app.shared.logging import setup_logging

logger = logging.getLogger(__name__)

SCHEMA_FILE = PROJECT_ROOT / "sql" / "schema.sql"


def _statements() -> list[str]:
    """把 schema.sql 按分号切成一条条语句，去掉空行和纯注释。"""
    if not SCHEMA_FILE.exists():
        raise FileNotFoundError(f"找不到建表脚本：{SCHEMA_FILE}")

    text = SCHEMA_FILE.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if not line.strip().startswith("--")]
    raw = "\n".join(lines)

    return [item.strip() for item in raw.split(";") if item.strip()]


def main() -> int:
    settings = build_settings()
    setup_logging(settings.log_level)
    config = settings.mysql

    if not config.configured:
        logger.error("没有配置 MySQL 密码（MYSQL_PASSWORD），无法初始化")
        return 1

    logger.info("目标库：%s@%s:%s/%s", config.user, config.host, config.port, config.database)

    # 建库前不能指定 database，否则库不存在时连不上
    try:
        connection = pymysql.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            charset="utf8mb4",
            cursorclass=DictCursor,
            connect_timeout=5,
            autocommit=True,
        )
    except pymysql.err.OperationalError as exc:
        logger.error("连不上 MySQL：%s", exc)
        logger.error("检查 .env 里的 MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD")
        return 1

    try:
        with connection.cursor() as cursor:
            for statement in _statements():
                cursor.execute(statement)
                head = " ".join(statement.split())[:60]
                logger.info("已执行：%s…", head)

            # 建完立刻验一遍，避免「执行没报错但对象不存在」
            cursor.execute(f"SHOW TABLES FROM `{config.database}`")
            tables = [list(row.values())[0] for row in cursor.fetchall()]
            if "qa_answer_records" not in tables:
                logger.error("建表后仍未找到 qa_answer_records，请检查 schema.sql")
                return 1

            cursor.execute(f"SELECT COUNT(*) AS c FROM `{config.database}`.`qa_answer_records`")
            count = cursor.fetchone()["c"]
    finally:
        connection.close()

    logger.info("完成：qa_answer_records 就绪，当前 %s 条记录", count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
