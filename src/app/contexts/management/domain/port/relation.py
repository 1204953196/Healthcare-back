"""关系管理端口。

关系模块只通过 NodeLookup（节点模块暴露的只读端口）检查端点，
不会直接读写节点变更单或节点发布器。
"""
from __future__ import annotations

from typing import Protocol

from app.contexts.management.domain.model.relation_change import RelationChange


class RelationChangeRepository(Protocol):
    def list(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[RelationChange]:
        ...

    def count(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
    ) -> int:
        """符合当前筛选条件的总条数；供前端按 offset 拉全量。"""
        ...

    def get(self, change_id: str) -> RelationChange | None:
        ...

    def save(self, change: RelationChange) -> None:
        ...

    def delete(self, change_id: str) -> None:
        ...

    def delete_by_endpoint(self, label: str, name: str) -> int:
        """删除所有引用该节点的关系变更单（任意状态）；返回删除条数。

        节点删除必须一并清理相关关系，否则关系管理里会留下永久无法发布的
        悬空变更单。
        """
        ...

    def delete_published_by_edge(
        self,
        source_label: str,
        source_name: str,
        relation_type: str,
        target_label: str,
        target_name: str,
    ) -> int:
        """删除与某条图谱边对应的已发布变更单；返回删除条数。"""
        ...


class RelationPublisher(Protocol):
    def publish(self, change: RelationChange) -> None:
        """建立或更新一条边：幂等 MERGE，只影响这一条边。"""
        ...

    def unpublish(self, change: RelationChange) -> None:
        """删除这一条边，不影响端点节点及该节点的其他边。"""
        ...
