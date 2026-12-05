"""节点管理端口。

NodeLookup 是关系模块查询节点是否存在的入口：关系模块只依赖这个只读端口，
不依赖节点仓储、节点变更单或节点发布器。
"""
from __future__ import annotations

from typing import Protocol

from app.contexts.management.domain.model.knowledge import NodeRef
from app.contexts.management.domain.model.node_change import NodeChange


class NodeChangeRepository(Protocol):
    def list(
        self,
        status: str = "",
        keyword: str = "",
        limit: int = 20,
        offset: int = 0,
        label: str = "",
    ) -> list[NodeChange]:
        ...

    def count(self, status: str = "", keyword: str = "", label: str = "") -> int:
        """符合当前筛选条件的总条数；供前端服务端分页展示。"""
        ...

    def get(self, change_id: str) -> NodeChange | None:
        ...

    def find_by_label_name(
        self, label: str, name: str, exclude_change_id: str = ""
    ) -> NodeChange | None:
        """按标签 + 名称查草稿；编辑时传 exclude_change_id 排除自身。"""
        ...

    def save(self, change: NodeChange) -> None:
        ...

    def delete(self, change_id: str) -> None:
        ...

    def delete_published_by_label_name(self, label: str, name: str) -> int:
        """删除与某条图谱节点对应的已发布变更单；返回删除条数。

        在节点管理里直接删除图谱节点后，流程表里不能再留下「已发布」的
        节点变更单，否则列表会显示一个实际上已不存在的节点。
        """
        ...


class NodePublisher(Protocol):
    def publish(self, node: NodeChange) -> None:
        """把已审核的节点写入图谱：幂等 MERGE，不涉及任何边。"""
        ...

    def unpublish(self, node: NodeChange) -> None:
        """撤回节点。Neo4j 的 DETACH DELETE 会连带删除 incident 边。"""
        ...


class NodeLookup(Protocol):
    def exists(self, ref: NodeRef) -> bool:
        """图谱中是否已有该节点；供关系发布前校验端点。"""
        ...
