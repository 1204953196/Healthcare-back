"""实体词典端口。

词典从哪来（Neo4j、文件、数据库）是基础设施层的事，领域只要求「给我一份词典」。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary


class EntityDictionaryPort(Protocol):
    def load(self) -> EntityDictionary:
        """加载全量实体名。允许耗时，实现方应在内部缓存。"""
        ...
