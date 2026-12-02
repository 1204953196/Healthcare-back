"""配置查看与修改用例。

口径：非敏感项可见、敏感项脱敏可见；可改项走白名单。
覆盖值写入 management_config_overrides，下次启动生效——这样不会出现
「管理端点了保存，但问答链路正在用一个半新半旧的参数」这种难排查状态。
"""
from __future__ import annotations

from app.config import Settings
from app.contexts.management.domain.port.config import AuditRepository, ConfigOverrideRepository
from app.contexts.management.domain.service.config_guard import is_allowed, is_sensitive, mask, normalize
from app.shared.errors import ConfigKeyNotAllowedError

RESTART_REQUIRED = True


class ListConfigs:
    def __init__(self, settings: Settings, overrides: ConfigOverrideRepository) -> None:
        self._settings = settings
        self._overrides = overrides

    def _base_values(self) -> list[tuple[str, str, str]]:
        """(键, 当前值, 说明)。敏感值只在这里出现，出用例前一律 mask。"""
        return [
            ("APP_NAME", self._settings.app.name, "应用名称（只读）"),
            ("API_PREFIX", self._settings.app.api_prefix, "接口前缀（只读）"),
            ("ENABLE_PERSISTENCE", str(self._settings.features.persistence), "问答记录持久化（只读）"),
            ("ENABLE_CACHE", str(self._settings.features.cache), "重复问题缓存（只读）"),
            ("ENABLE_RAG", str(self._settings.features.rag), "文献检索（只读）"),
            ("RAG_TOP_K", str(self._settings.rag.top_k), "最终进入回答的文献块数"),
            ("RAG_MIN_SCORE", str(self._settings.rag.min_score), "文献相关性下限"),
            ("RAG_MIXED_MIN_SCORE", str(self._settings.rag.mixed_min_score), "混合作答的文献下限"),
            ("RAG_MIXED_LIMIT", str(self._settings.rag.mixed_limit), "混合作答最多引用文献块数"),
            ("RAG_ALWAYS_RETRIEVE", str(self._settings.rag.always_retrieve), "是否每次提问都检索"),
            ("CACHE_TTL_SECONDS", str(self._settings.cache.ttl_seconds), "重复问题缓存秒数"),
            ("CACHE_MAX_ENTRIES", str(self._settings.cache.max_entries), "缓存最大条目数"),
            ("CHAT_HISTORY_TURNS", str(self._settings.chat.history_turns), "多轮对话携带轮数"),
            ("CHAT_HISTORY_CHAR_BUDGET", str(self._settings.chat.history_char_budget), "历史字数预算"),
            ("NEO4J_URI", self._settings.neo4j.uri, "图谱地址（只读）"),
            ("MYSQL_HOST", self._settings.mysql.host, "数据库地址（只读）"),
            ("NEO4J_PASSWORD", self._settings.neo4j.password, "图谱密码（敏感）"),
            ("MYSQL_PASSWORD", self._settings.mysql.password, "数据库密码（敏感）"),
            ("DEEPSEEK_API_KEY", self._settings.llm.api_key, "模型密钥（敏感）"),
        ]

    def execute(self) -> list[dict]:
        overrides = self._overrides.all()
        items: list[dict] = []
        for key, value, description in self._base_values():
            override = overrides.get(key)
            items.append(
                {
                    "key": key,
                    "value": mask(key, value),
                    "sensitive": is_sensitive(key),
                    "editable": is_allowed(key),
                    "override": override if key in overrides else None,
                    "restart_required": RESTART_REQUIRED and is_allowed(key),
                    "description": description,
                }
            )
        return items


class UpdateConfig:
    def __init__(self, overrides: ConfigOverrideRepository, audit: AuditRepository) -> None:
        self._overrides = overrides
        self._audit = audit

    def execute(self, key: str, value: str, operator: str = "admin") -> dict:
        if not is_allowed(key):
            raise ConfigKeyNotAllowedError()
        try:
            normalized = normalize(key, value)
        except (TypeError, ValueError) as exc:
            raise ConfigKeyNotAllowedError(detail=str(exc)) from exc
        self._overrides.set(key, normalized, operator)
        self._audit.append(
            "config.update", "config", key,
            {"value": normalized, "restart_required": RESTART_REQUIRED}, operator,
        )
        return {"key": key, "value": normalized, "restart_required": RESTART_REQUIRED}
