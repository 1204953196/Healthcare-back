"""配置查看与修改用例。

口径：非敏感项可见、敏感项脱敏可见；可改项走白名单。
覆盖值写入 management_config_overrides 后立即作用到运行中的问答链路，
同时保留在库里，供进程重启后继续生效。

Phase 1 起，配置不只是 9 个固定旋钮：检索权重、RRF、候选数、切片、
模型名/地址都进入同一份白名单。切片/Embedding/功能开关会标明
「需重启」或「需重建索引」，避免把保存成功误当成已完全生效。
"""
from __future__ import annotations

from collections.abc import Callable

from app.config import Settings
from app.contexts.management.domain.port.config import AuditRepository, ConfigOverrideRepository
from app.contexts.management.domain.service.config_guard import (
    group_of,
    is_allowed,
    is_index_rebuild_required,
    is_restart_required,
    is_sensitive,
    mask,
    normalize,
)
from app.shared.errors import ConfigKeyNotAllowedError

RESTART_REQUIRED = False


class ListConfigs:
    def __init__(self, settings: Settings, overrides: ConfigOverrideRepository) -> None:
        self._settings = settings
        self._overrides = overrides

    def _base_values(self) -> list[tuple[str, str, str]]:
        """(键, 当前值, 说明)。敏感值只在这里出现，出用例前一律 mask。"""
        rag = self._settings.rag
        llm = self._settings.llm
        return [
            # ---- 应用与开关 ----
            ("APP_NAME", self._settings.app.name, "应用名称（只读）"),
            ("API_PREFIX", self._settings.app.api_prefix, "接口前缀（只读）"),
            ("ENABLE_PERSISTENCE", str(self._settings.features.persistence), "问答记录持久化（只读，改环境变量）"),
            ("ENABLE_CACHE", str(self._settings.features.cache), "重复问题缓存（只读，改环境变量）"),
            ("ENABLE_RAG", str(self._settings.features.rag), "文献检索（只读，改环境变量）"),
            # ---- 文献检索：召回与融合 ----
            ("RAG_TOP_K", str(rag.top_k), "最终进入回答的文献块数"),
            ("RAG_MIN_SCORE", str(rag.min_score), "文献相关性下限（0~1）"),
            ("RAG_SCORE_MARGIN", str(rag.score_margin), "相对本轮最高分的容差（0~1）"),
            ("RAG_MIXED_MIN_SCORE", str(rag.mixed_min_score), "混合作答的文献下限（0~1）"),
            ("RAG_MIXED_LIMIT", str(rag.mixed_limit), "混合作答最多引用文献块数"),
            ("RAG_CANDIDATES", str(rag.candidates), "稠密向量召回候选数"),
            ("RAG_SPARSE_CANDIDATES", str(rag.sparse_candidates), "BM25 稀疏召回候选数"),
            ("RAG_DENSE_WEIGHT", str(rag.dense_weight), "稠密向量融合权重（0~1）"),
            ("RAG_SPARSE_WEIGHT", str(rag.sparse_weight), "BM25 融合权重（0~1）"),
            ("RAG_FUSION", rag.fusion, "融合算法：weighted / rrf"),
            ("RAG_RRF_K", str(rag.rrf_k), "RRF 常数（融合算法为 rrf 时生效）"),
            ("RAG_SPARSE_RESERVE", str(rag.sparse_reserve), "给 BM25 独有命中保留的槽位"),
            ("RAG_SPARSE_MIN_SCORE", str(rag.sparse_min_score), "稀疏名额的余弦下限（0~1）"),
            ("RAG_LEXICAL_WEIGHT", str(rag.lexical_weight), "词法命中在排序中的权重（0~1）"),
            ("RAG_NEIGHBOR_EXPAND", str(rag.neighbor_expand), "命中块前后各扩展几块"),
            ("RAG_RETRIEVAL_MODE", rag.retrieval_mode, "检索方式：hybrid / dense"),
            ("RAG_CHUNK_SIZE", str(rag.chunk_size), "切片字数（改动需重建索引）"),
            ("RAG_CHUNK_OVERLAP", str(rag.chunk_overlap), "切片重叠字数（改动需重建索引）"),
            ("EMBEDDING_MODEL", rag.embedding_model, "向量模型（只读，改环境变量后需重建索引）"),
            ("RAG_ALWAYS_RETRIEVE", str(rag.always_retrieve), "是否每次提问都检索"),
            # ---- 上下文预算 ----
            ("RAG_CONTEXT_CHAR_BUDGET", str(rag.context_char_budget), "上下文总字数预算"),
            ("RAG_CONTEXT_CHUNK_CHARS", str(rag.context_chunk_chars), "单个文献块的字数上限"),
            ("RAG_MAX_CHUNKS_PER_DOC", str(rag.max_chunks_per_doc), "同一篇文献最多进入几条"),
            # ---- 图谱召回 ----
            ("GRAPH_RECALL_ENABLED", str(rag.graph_recall_enabled), "是否启用图谱子图召回（只读，改环境变量）"),
            ("GRAPH_RECALL_MAX_ENTITIES", str(rag.graph_recall_max_entities), "子图召回最多链接几个实体"),
            ("GRAPH_RECALL_PER_RELATION", str(rag.graph_recall_per_relation), "每类关系最多取几个邻居"),
            ("GRAPH_RECALL_MAX_ITEMS", str(rag.graph_recall_max_items), "单次召回最多保留几条事实"),
            ("GRAPH_RECALL_SUPPLEMENT_LIMIT", str(rag.graph_recall_supplement_limit), "精确查询已答时最多补几条"),
            ("GRAPH_RECALL_MIN_SCORE", str(rag.graph_recall_min_score), "图谱召回事实的最低分"),
            ("GRAPH_RECALL_HOPS", str(rag.graph_recall_hops), "关系路径最多几跳"),
            # ---- 缓存与会话 ----
            ("CACHE_TTL_SECONDS", str(self._settings.cache.ttl_seconds), "重复问题缓存秒数"),
            ("CACHE_MAX_ENTRIES", str(self._settings.cache.max_entries), "缓存最大条目数"),
            ("CHAT_HISTORY_TURNS", str(self._settings.chat.history_turns), "多轮对话携带轮数"),
            ("CHAT_HISTORY_CHAR_BUDGET", str(self._settings.chat.history_char_budget), "历史字数预算"),
            # ---- 模型 ----
            ("DEEPSEEK_MODEL", llm.model, "大模型名称"),
            ("DEEPSEEK_BASE_URL", llm.base_url, "大模型服务地址"),
            # ---- 连接与敏感项 ----
            ("NEO4J_URI", self._settings.neo4j.uri, "图谱地址（只读）"),
            ("MYSQL_HOST", self._settings.mysql.host, "数据库地址（只读）"),
            ("NEO4J_PASSWORD", self._settings.neo4j.password, "图谱密码（敏感）"),
            ("MYSQL_PASSWORD", self._settings.mysql.password, "数据库密码（敏感）"),
            ("DEEPSEEK_API_KEY", llm.api_key, "模型密钥（敏感）"),
        ]

    def execute(
        self, keyword: str = "", limit: int = 50, offset: int = 0
    ) -> dict:
        """按关键词过滤后在内存分页：配置项来自配置对象，本就不在数据库里。"""
        overrides = self._overrides.all()
        items: list[dict] = []
        needle = (keyword or "").strip().lower()
        for key, value, description in self._base_values():
            override = overrides.get(key)
            # 覆盖值已经作用到运行链路，「当前值」直接展示生效值。
            effective = override if is_allowed(key) and override is not None else value
            item = {
                "key": key,
                "value": mask(key, effective),
                "sensitive": is_sensitive(key),
                "editable": is_allowed(key),
                "override": override if key in overrides else None,
                "restart_required": is_restart_required(key),
                "requires_index_rebuild": is_index_rebuild_required(key),
                "group": group_of(key),
                "description": description,
            }
            if needle and not any(
                needle in str(item[field]).lower() for field in ("key", "value", "description")
            ):
                continue
            items.append(item)

        total = len(items)
        safe_limit = max(1, min(int(limit), 200))
        start = max(0, int(offset))
        return {"total": total, "items": items[start:start + safe_limit]}


class UpdateConfig:
    def __init__(
        self,
        overrides: ConfigOverrideRepository,
        audit: AuditRepository,
        apply_runtime: Callable[[str, str], None] | None = None,
    ) -> None:
        self._overrides = overrides
        self._audit = audit
        self._apply_runtime = apply_runtime

    def execute(self, key: str, value: str, operator: str = "admin") -> dict:
        if not is_allowed(key):
            raise ConfigKeyNotAllowedError()
        try:
            normalized = normalize(key, value)
        except (TypeError, ValueError) as exc:
            raise ConfigKeyNotAllowedError(detail=str(exc)) from exc
        self._overrides.set(key, normalized, operator)
        if self._apply_runtime is not None:
            self._apply_runtime(key, normalized)
        self._audit.append(
            "config.update", "config", key,
            {
                "value": normalized,
                "applied_immediately": not is_restart_required(key)
                and not is_index_rebuild_required(key),
            },
            operator,
        )
        return {
            "key": key,
            "value": normalized,
            "restart_required": is_restart_required(key),
            "requires_index_rebuild": is_index_rebuild_required(key),
        }
