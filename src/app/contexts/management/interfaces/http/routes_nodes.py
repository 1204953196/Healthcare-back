"""节点管理接口：节点的创建、编辑、删除、查询与属性维护。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.mappers import to_node_item
from app.contexts.management.interfaces.http.schemas import (
    NodeBatchRequest,
    NodeImportError,
    NodeImportResult,
    NodeItem,
    NodeList,
    NodePayload,
    StatusActionRequest,
)

router = APIRouter(prefix="/nodes", tags=["管理后台·节点管理"])

GUARDS = [
    Depends(require_permission("knowledge.nodes")),
    Depends(require_management_storage),
]


@router.get("", response_model=NodeList, summary="节点变更单列表", dependencies=GUARDS)
def list_nodes(
    request: Request,
    status: str = Query(default="", description="draft/pending_review/approved/published/rejected"),
    keyword: str = Query(default="", max_length=128, description="名称或变更单号"),
    label: str = Query(default="", max_length=64, description="节点类型（标签）"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
) -> NodeList:
    use_case = request.app.state.container.mgmt_list_nodes
    items = use_case.execute(
        status=status, keyword=keyword, label=label, limit=limit, offset=offset
    )
    mapped = [to_node_item(item) for item in items]
    total = use_case.count(status=status, keyword=keyword, label=label)
    return NodeList(total=max(total, len(mapped)), items=mapped)


@router.post(
    "", response_model=NodeItem, status_code=201, summary="新建节点草稿", dependencies=GUARDS
)
def create_node(
    payload: NodePayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> NodeItem:
    node = request.app.state.container.mgmt_save_node.execute(
        label=payload.label,
        name=payload.name,
        properties=payload.properties,
        operator=identity.username,
    )
    return to_node_item(node)


@router.post(
    "/import",
    response_model=NodeImportResult,
    status_code=201,
    summary="批量导入节点草稿",
    description="逐条校验并创建草稿，失败项返回原因，不影响其余条目；只写流程表，不写 Neo4j。",
    dependencies=GUARDS,
)
def import_nodes(
    payload: NodeBatchRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> NodeImportResult:
    created, errors = request.app.state.container.mgmt_import_nodes.execute(
        [item.model_dump() for item in payload.items], operator=identity.username
    )
    return NodeImportResult(
        total=len(payload.items),
        created=len(created),
        failed=len(errors),
        items=[to_node_item(node) for node in created],
        errors=[NodeImportError(**error) for error in errors],
    )


@router.patch(
    "/{change_id}",
    response_model=NodeItem,
    summary="编辑节点草稿",
    description="仅 draft / rejected 状态可编辑，包含属性维护。",
    dependencies=GUARDS,
)
def update_node(
    change_id: str,
    payload: NodePayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> NodeItem:
    node = request.app.state.container.mgmt_save_node.execute(
        label=payload.label,
        name=payload.name,
        properties=payload.properties,
        change_id=change_id,
        operator=identity.username,
    )
    return to_node_item(node)


@router.post(
    "/{change_id}/status",
    response_model=NodeItem,
    summary="推进节点审核状态",
    description="submit → approve/reject → publish → unpublish；publish 只写节点到 Neo4j。",
    dependencies=GUARDS,
)
def change_node_status(
    change_id: str,
    payload: StatusActionRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> NodeItem:
    node = request.app.state.container.mgmt_change_node_status.execute(
        change_id, payload.action, note=payload.note, operator=identity.username
    )
    return to_node_item(node)


@router.delete(
    "/{change_id}",
    status_code=204,
    summary="删除节点",
    description=(
        "节点管理统一删除变更单与图谱：任意状态都可删除；"
        "已发布节点会先从图谱撤回，并连同相关关系变更单一并删除。"
    ),
    dependencies=GUARDS,
)
def delete_node(
    change_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_delete_node.execute(
        change_id, operator=identity.username
    )
    return Response(status_code=204)
