"""初始化数据库：建库、建表。

用法：

    $env:PYTHONPATH = "$PWD\src"
    python -m app.initdb

为什么单独做一个命令，而不是启动时自动建：
    DDL 是需要人知情并担责的操作，不该藏在服务启动里。
    「启动时静默建表」在生产环境是危险的——指向了错误的库也会照样建出来。

命令是幂等的，反复执行不会动已有数据。
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime

import pymysql
from pymysql.cursors import DictCursor

from app.config import PROJECT_ROOT, build_settings
from app.contexts.consultation.domain.model.conversation import make_title
from app.contexts.management.domain.service.permissions import (
    LEGACY_ROLE_ADMIN,
    LEGACY_ROLE_MAINTAINER,
    PERMISSION_KEYS,
    ROLE_MANAGER,
)
from app.shared.logging import setup_logging

logger = logging.getLogger(__name__)

SCHEMA_FILE = PROJECT_ROOT / "sql" / "schema.sql"

# 改造为多轮助手后新加的列。
#
# 为什么不在 schema.sql 里写 ALTER：MySQL 没有 `ADD COLUMN IF NOT EXISTS`，
# 重复执行会报 1060，整个幂等性就断了。所以补列走这里——
# 先查 information_schema，缺了才 ALTER。新库由 CREATE TABLE 直接建好，
# 这一步自然什么都不做。
MIGRATION_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "qa_answer_records": [
        ("conversation_id", "VARCHAR(64) NULL COMMENT '所属会话，老数据为空' AFTER `answer_id`"),
        ("turn_index", "INT NOT NULL DEFAULT 0 COMMENT '会话内序号，从 1 开始' AFTER `conversation_id`"),
        ("interrupted", "TINYINT(1) NOT NULL DEFAULT 0 COMMENT '流式中断的半截回答' AFTER `turn_index`"),
        # 管理端「问答排查」需要看到当轮检索轨迹与接地校验结论，不能只靠日志。
        ("rag_trace_json", "JSON NULL COMMENT '检索执行轨迹' AFTER `evidence_json`"),
        ("evidence_total", "INT NULL COMMENT '知识图谱真实命中总数（依据可能被截断）' AFTER `evidence_json`"),
        ("grounding_json", "JSON NULL COMMENT '接地校验结论' AFTER `rag_trace_json`"),
        ("used_model", "TINYINT(1) NOT NULL DEFAULT 0 COMMENT '正文是否由模型生成' AFTER `interrupted`"),
    ],
    # 老库只有 filename/size/chunks/index_version，补齐文献元数据列。
    # 全部给默认值，存量行升级后仍可正常列出。
    "management_documents": [
        ("doc_id", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '文献标识，与向量库一致' AFTER `filename`"),
        ("title", "VARCHAR(512) NOT NULL DEFAULT '' COMMENT '文献标题' AFTER `doc_id`"),
        ("authors", "VARCHAR(1024) NOT NULL DEFAULT '' COMMENT '作者' AFTER `title`"),
        ("publish_year", "SMALLINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '发表年份' AFTER `authors`"),
        ("abstract", "TEXT NULL COMMENT '摘要' AFTER `publish_year`"),
        ("doi", "VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'DOI' AFTER `abstract`"),
        ("content_hash", "CHAR(64) NOT NULL DEFAULT '' COMMENT '文件 SHA256' AFTER `doi`"),
        ("status", "VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT '状态' AFTER `index_version`"),
    ],
    # 用户管理：老库的账号没有 permissions_json，补成 NULL（等价于空权限）。
    "management_admins": [
        ("permissions_json", "JSON NULL COMMENT '功能权限键数组' AFTER `role`"),
    ],
}

MIGRATION_INDEXES: list[tuple[str, str, str]] = [
    ("qa_answer_records", "idx_conversation", "(`conversation_id`, `turn_index`)"),
    # 管理端列表：分页排序键与高频过滤条件补齐索引（新库由 schema.sql 直接建好）。
    ("management_node_changes", "idx_node_updated", "(`updated_at`, `change_id`)"),
    ("management_relation_changes", "idx_relation_updated", "(`updated_at`, `change_id`)"),
    ("management_documents", "idx_doc_status_filename", "(`status`, `filename`)"),
    ("management_documents", "idx_doc_status_year", "(`status`, `publish_year`, `filename`)"),
    ("management_admins", "idx_admin_role_active", "(`role`, `is_active`)"),
]

REQUIRED_TABLES = (
    "conversations",
    "qa_answer_records",
    "management_admins",
    "management_admin_sessions",
    "management_knowledge_changes",
    "management_node_changes",
    "management_relation_changes",
    "management_documents",
    "management_document_chunks",
    "management_index_versions",
    "management_config_overrides",
    "management_audit_logs",
)

# 老记录接入会话时用的前缀。一眼能看出这段会话是从改造前的单轮记录搬过来的。
LEGACY_PREFIX = "legacy-"


def _adopt_legacy_rows(cursor, database: str) -> int:
    """把改造前的单轮记录接进会话模型：一条老记录 = 一段单轮会话。

    为什么不是「全部塞进一个迁移前会话」：老记录彼此无关（「肺炎」「女性疾病」…），
    合并成一节对话后，轮次上下文是假的。按条拆开，每段会话都还原成它本来的样子——
    一问、一答。

    幂等：只处理 conversation_id 为空的行，处理完立刻打上归属，重跑不再命中。
    """
    cursor.execute(
        f"SELECT * FROM `{database}`.`qa_answer_records` "
        "WHERE conversation_id IS NULL OR conversation_id = '' ORDER BY created_at"
    )
    rows = cursor.fetchall()
    for row in rows:
        conversation_id = f"{LEGACY_PREFIX}{row['answer_id']}"[:64]
        created = row.get("created_at") or datetime.now()
        cursor.execute(
            f"INSERT INTO `{database}`.`conversations` "
            "(conversation_id, title, operator, turn_count, last_question, created_at, updated_at) "
            "VALUES (%s, %s, %s, 1, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE conversation_id = conversation_id",
            (
                conversation_id,
                make_title(row["question"] or ""),
                row.get("operator"),
                (row["question"] or "")[:512],
                created,
                created,
            ),
        )
        cursor.execute(
            f"UPDATE `{database}`.`qa_answer_records` SET conversation_id = %s, turn_index = 1 "
            "WHERE answer_id = %s",
            (conversation_id, row["answer_id"]),
        )
    return len(rows)


def _migrate_knowledge_modules(cursor, database: str) -> tuple[int, int]:
    """把旧合并变更单拆成节点/关系两张表。INSERT IGNORE 保证可重复执行。"""
    cursor.execute(f"SELECT * FROM `{database}`.`management_knowledge_changes`")
    rows = cursor.fetchall()
    node_count = 0
    relation_count = 0

    for row in rows:
        change_id = row["change_id"]
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        properties = payload.get("properties") or {}
        if not isinstance(properties, dict):
            properties = {}

        cursor.execute(
            f"INSERT IGNORE INTO `{database}`.`management_node_changes` "
            "(change_id, label, name, properties_json, status, review_note, created_by, "
            "published_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                change_id,
                row["label"],
                row["name"],
                json.dumps({"properties": properties}, ensure_ascii=False),
                row["status"],
                row.get("review_note") or "",
                row.get("created_by") or "admin",
                row.get("published_at"),
                row["created_at"],
                row["updated_at"],
            ),
        )
        node_count += cursor.rowcount

        for index, relation in enumerate(payload.get("relations") or [], start=1):
            if not isinstance(relation, dict):
                continue
            cursor.execute(
                f"INSERT IGNORE INTO `{database}`.`management_relation_changes` "
                "(change_id, source_label, source_name, relation_type, target_label, target_name, "
                "status, review_note, created_by, published_at, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    f"{change_id}-r{index}"[:64],
                    row["label"],
                    row["name"],
                    str(relation.get("type") or ""),
                    str(relation.get("target_label") or ""),
                    str(relation.get("target_name") or ""),
                    row["status"],
                    row.get("review_note") or "",
                    row.get("created_by") or "admin",
                    row.get("published_at"),
                    row["created_at"],
                    row["updated_at"],
                ),
            )
            relation_count += cursor.rowcount

    return node_count, relation_count


def _has_column(cursor, database: str, table: str, column: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s LIMIT 1",
        (database, table, column),
    )
    return cursor.fetchone() is not None


def _has_index(cursor, database: str, table: str, index: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s LIMIT 1",
        (database, table, index),
    )
    return cursor.fetchone() is not None


def _migrate(cursor, database: str) -> None:
    """给已存在的旧表补列、补索引。重复执行安全。"""
    for table, columns in MIGRATION_COLUMNS.items():
        for column, definition in columns:
            if _has_column(cursor, database, table, column):
                continue
            logger.info("补列：%s.%s", table, column)
            cursor.execute(f"ALTER TABLE `{database}`.`{table}` ADD COLUMN `{column}` {definition}")

    for table, index, columns in MIGRATION_INDEXES:
        if _has_index(cursor, database, table, index):
            continue
        logger.info("补索引：%s.%s", table, index)
        cursor.execute(f"ALTER TABLE `{database}`.`{table}` ADD KEY `{index}` {columns}")



def _migrate_unified_manager_role(cursor, database: str) -> int:
    """把历史的 admin / maintainer 双角色统一为 manager。

    旧模型里 admin 隐含全部权限；统一后权限必须显式保存，因此对历史 admin
    无条件写入全量权限（不只是空权限的行）。历史 maintainer 保留原有权限集合。
    重复执行安全：角色更新完成后，权限补全条件不再命中。
    """
    all_permissions = json.dumps(list(PERMISSION_KEYS), ensure_ascii=False)
    cursor.execute(
        f"UPDATE `{database}`.`management_admins` SET permissions_json = %s "
        "WHERE role = %s",
        (all_permissions, LEGACY_ROLE_ADMIN),
    )
    changed = cursor.rowcount
    cursor.execute(
        f"UPDATE `{database}`.`management_admins` SET role = %s "
        "WHERE role IN (%s, %s)",
        (ROLE_MANAGER, LEGACY_ROLE_ADMIN, LEGACY_ROLE_MAINTAINER),
    )
    return changed + cursor.rowcount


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

            # 老库升级：CREATE TABLE IF NOT EXISTS 不会给已有的表补列
            _migrate(cursor, config.database)

            # 管理端统一角色：admin / maintainer -> manager（权限显式化）
            unified = _migrate_unified_manager_role(cursor, config.database)
            if unified:
                logger.info("管理端角色已统一为 manager，处理账号变更 %s 条", unified)

            # 老记录也要能在新界面里翻到，否则改造之日就是历史丢失那天
            adopted = _adopt_legacy_rows(cursor, config.database)
            if adopted:
                logger.info("存量记录已接入会话：%s 条", adopted)

            knowledge_nodes, knowledge_relations = _migrate_knowledge_modules(
                cursor, config.database
            )
            if knowledge_nodes or knowledge_relations:
                logger.info(
                    "存量知识已拆分：节点 %s 条，关系 %s 条",
                    knowledge_nodes,
                    knowledge_relations,
                )

            # 建完立刻验一遍，避免「执行没报错但对象不存在」
            cursor.execute(f"SHOW TABLES FROM `{config.database}`")
            tables = [list(row.values())[0] for row in cursor.fetchall()]
            missing = [name for name in REQUIRED_TABLES if name not in tables]
            if missing:
                logger.error("建表后仍未找到 %s，请检查 schema.sql", "、".join(missing))
                return 1

            cursor.execute(f"SELECT COUNT(*) AS c FROM `{config.database}`.`qa_answer_records`")
            count = cursor.fetchone()["c"]
            cursor.execute(f"SELECT COUNT(*) AS c FROM `{config.database}`.`conversations`")
            conversation_count = cursor.fetchone()["c"]
    finally:
        connection.close()

    logger.info(
        "完成：conversations %s 段，qa_answer_records %s 条",
        conversation_count,
        count,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
