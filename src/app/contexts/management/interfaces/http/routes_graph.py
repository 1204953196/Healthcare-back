"""图谱实况接口：列出并维护 Neo4j 中当前存在的节点、属性与关系。

浏览是只读的；节点删除、关系删除与关系类型变更直接维护已发布图谱，
并同步清理 MySQL 中的流程记录，避免「图谱已删、变更单还在」的幽灵数据。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.mappers import (
    to_graph_node_list,
    to_graph_relation_list,
    to_graph_relation_type_list,
    to_graph_snapshot,
    to_node_delete_result,
    to_relation_delete_result,
)
from app.contexts.management.interfaces.http.schemas import (
    GraphMutationResult,
    GraphNodeList,
    GraphRelationList,
    GraphRelationTypeList,
    GraphSnapshotResponse,
)

router = APIRouter(prefix="/graph", tags=["管理后台·图谱浏览"])

GUARDS = [
    Depends(require_permission("knowledge.graph")),
    Depends(require_management_storage),
]


@router.get(
    "",
    response_model=GraphSnapshotResponse,
    summary="图谱实况快照",
    description="列出 Neo4j 当前节点（含属性）与关系（含两端节点），只读，不改变审核流程。",
    dependencies=GUARDS,
)
def get_graph_snapshot(
    request: Request,
    node_limit: int = Query(default=2000, ge=1, le=5000, description="最多返回的节点数"),
    relation_limit: int = Query(default=5000, ge=1, le=10000, description="最多返回的关系数"),
    _: AdminIdentity = Depends(require_admin),
) -> GraphSnapshotResponse:
    snapshot = request.app.state.container.mgmt_view_graph.execute(
        node_limit=node_limit, relation_limit=relation_limit
    )
    return to_graph_snapshot(snapshot, node_limit, relation_limit)


@router.get(
    "/relation-types",
    response_model=GraphRelationTypeList,
    summary="图谱关系类型清单",
    description="返回 Neo4j 中真实存在的关系类型及条数，供筛选器使用，与分页无关。",
    dependencies=GUARDS,
)
def list_graph_relation_types(
    request: Request,
    _: AdminIdentity = Depends(require_admin),
) -> GraphRelationTypeList:
    types = request.app.state.container.mgmt_list_graph_relation_types.execute()
    return to_graph_relation_type_list(types)


@router.get(
    "/nodes",
    response_model=GraphNodeList,
    summary="图谱节点分页清单",
    description="按 offset 分批返回节点；keyword/label 下推到 Neo4j，total 为筛选后的真实总数。",
    dependencies=GUARDS,
)
def list_graph_nodes(
    request: Request,
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    limit: int = Query(default=20, ge=1, le=500, description="本页条数"),
    keyword: str = Query(default="", max_length=128, description="节点名称关键词"),
    label: str = Query(default="", max_length=64, description="节点标签"),
    _: AdminIdentity = Depends(require_admin),
) -> GraphNodeList:
    page = request.app.state.container.mgmt_view_graph_nodes.execute(
        offset, limit, keyword, label
    )
    return to_graph_node_list(page)


@router.get(
    "/relations",
    response_model=GraphRelationList,
    summary="图谱关系分页清单",
    description="按 offset 分批返回关系；类型/端点/关键词下推到 Neo4j，total 为筛选后的真实总数。",
    dependencies=GUARDS,
)
def list_graph_relations(
    request: Request,
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    limit: int = Query(default=20, ge=1, le=500, description="本页条数"),
    relation_type: str = Query(default="", max_length=64, description="Neo4j 真实关系类型"),
    keyword: str = Query(default="", max_length=128, description="两端节点名称关键词"),
    source_name: str = Query(default="", max_length=128, description="起点节点名称"),
    target_name: str = Query(default="", max_length=128, description="终点节点名称"),
    _: AdminIdentity = Depends(require_admin),
) -> GraphRelationList:
    page = request.app.state.container.mgmt_view_graph_relations.execute(
        offset, limit, relation_type, keyword, source_name, target_name
    )
    return to_graph_relation_list(page)


@router.delete(
    "/nodes/{node_id}",
    response_model=GraphMutationResult,
    summary="删除图谱节点",
    description=(
        "按 Neo4j elementId 删除节点，DETACH DELETE 会一并删除它的全部关系；"
        "同时清理引用该节点的关系变更单和对应的已发布节点变更单。"
    ),
    dependencies=GUARDS,
)
def delete_graph_node(
    node_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> GraphMutationResult:
    result = request.app.state.container.mgmt_delete_graph_node.execute(
        node_id, operator=identity.username
    )
    return to_node_delete_result(result)


@router.delete(
    "/relations/{relation_id}",
    response_model=GraphMutationResult,
    summary="删除图谱关系",
    description="删除一条边，并清理对应的已发布关系变更单；不影响两端节点。",
    dependencies=GUARDS,
)
def delete_graph_relation(
    relation_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> GraphMutationResult:
    result = request.app.state.container.mgmt_delete_graph_relation.execute(
        relation_id, operator=identity.username
    )
    return to_relation_delete_result(result)

