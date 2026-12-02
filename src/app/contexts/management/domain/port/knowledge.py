"""知识变更存取与发布端口。

变更单存 MySQL（过程数据），发布目标仍是 Neo4j（事实源）。
consultation 侧的只读 KnowledgeGraphPort 不在这里被改写。
"""
from __future__ import annotations

from typing import Protocol

from app.contexts.management.domain.model.knowledge import KnowledgeChange, Relation


class KnowledgeChangeRepository(Protocol):
    def list(self, status: str = "", keyword: str = "", limit: int = 50) -> list[KnowledgeChange]:
        ...

    def get(self, change_id: str) -> KnowledgeChange | None:
        ...

    def save(self, change: KnowledgeChange) -> None:
        """新增或更新整条变更单（按 change_id 判断）。"""
        ...

    def delete(self, change_id: str) -> None:
        ...


class KnowledgePublisher(Protocol):
    def publish(
        self,
        label: str,
        name: str,
        properties: dict[str, str],
        relations: list[Relation],
    ) -> None:
        """把一条已审核的变更写入图谱：幂等 MERGE，不产生重复节点/关系。"""
        ...

    def unpublish(self, label: str, name: str) -> None:
        """撤回发布：只删该节点及其边，不删关系目标节点。"""
        ...
