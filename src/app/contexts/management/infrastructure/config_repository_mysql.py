"""配置覆盖项仓储。敏感项不写这张表（见 config_guard）。"""
from __future__ import annotations

from datetime import datetime

from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.domain.port.config import ConfigOverrideRepository


class MySQLConfigOverrideRepository(ConfigOverrideRepository):
    TABLE = "management_config_overrides"

    def __init__(self, mysql: MySQLClient) -> None:
        self._mysql = mysql

    def all(self) -> dict[str, str]:
        rows = self._mysql.query(f"SELECT config_key, config_value FROM `{self.TABLE}`")
        return {row["config_key"]: row["config_value"] for row in rows}

    def get(self, key: str) -> str | None:
        row = self._mysql.query_one(
            f"SELECT config_value FROM `{self.TABLE}` WHERE config_key = %s", (key,)
        )
        return row["config_value"] if row else None

    def set(self, key: str, value: str, operator: str) -> None:
        self._mysql.execute(
            f"INSERT INTO `{self.TABLE}` (config_key, config_value, updated_by, updated_at) "
            "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
            "config_value=VALUES(config_value), updated_by=VALUES(updated_by), "
            "updated_at=VALUES(updated_at)",
            (key, value, operator, datetime.now()),
        )
