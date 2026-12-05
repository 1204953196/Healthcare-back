"""关系管理接口：关系的建立、修改、删除与查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.mappers import to_relation_item
from app.contexts.management.interfaces.http.schemas import (
    RelationBatchRequest,
    RelationImportError,
    RelationImportResult,
    RelationItem,
    RelationList,
    RelationPayload,
    StatusActionRequest,
)

router = APIRouter(prefix="/relations", tags=["管理后台·关系管理"])

GUARDS = [
    Depends(require_permission("knowledge.relations")),
    Depends(require_management_storage),
]


@router.get("", response_model=RelationList, summary="关系变更单列表", dependencies=GUARDS)
def list_relations(
    request: Request,
    status: str = Query(default="", description="draft/pending_review/approved/published/rejected"),
    keyword: str = Query(default="", max_length=128, description="源/目标名称或变更单号"),
    source_label: str = Query(default="", max_length=32, description="源节点标签"),
    relation_type: str = Query(default="", max_length=64, description="关系类型"),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0, description="跳过条数"),
) -> RelationList:
    use_case = request.app.state.container.mgmt_list_relations
    items = use_case.execute(
        status=status,
        keyword=keyword,
        source_label=source_label,
        relation_type=relation_type,
        limit=limit,
        offset=offset,
    )
    mapped = [to_relation_item(item) for item in items]
    total = use_case.count(
        status=status,
        keyword=keyword,
        source_label=source_label,
        relation_type=relation_type,
    )
    return RelationList(total=max(total, len(mapped)), items=mapped)


@router.post(
    "", response_model=RelationItem, status_code=201, summary="新建关系草稿", dependencies=GUARDS
)
def create_relation(
    payload: RelationPayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> RelationItem:
    change = request.app.state.container.mgmt_save_relation.execute(
        source_label=payload.source_label,
        source_name=payload.source_name,
        type=payload.type,
        target_label=payload.target_label,
        target_name=payload.target_name,
        operator=identity.username,
    )
    return to_relation_item(change)


@router.post(
    "/import",
    response_model=RelationImportResult,
    status_code=201,
    summary="批量导入关系草稿",
    description="逐条校验并创建草稿，失败项返回原因；发布时需两端节点已在图谱中。",
    dependencies=GUARDS,
)
def import_relations(
    payload: RelationBatchRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> RelationImportResult:
    created, errors = request.app.state.container.mgmt_import_relations.execute(
        [item.model_dump() for item in payload.items], operator=identity.username
    )
    return RelationImportResult(
        total=len(payload.items),
        created=len(created),
        failed=len(errors),
        items=[to_relation_item(change) for change in created],
        errors=[RelationImportError(**error) for error in errors],
    )


@router.patch(
    "/{change_id}",
    response_model=RelationItem,
    summary="编辑关系草稿",
    description="仅 draft / rejected 状态可编辑。",
    dependencies=GUARDS,
)
def update_relation(
    change_id: str,
    payload: RelationPayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> RelationItem:
    change = request.app.state.container.mgmt_save_relation.execute(
        source_label=payload.source_label,
        source_name=payload.source_name,
        type=payload.type,
        target_label=payload.target_label,
        target_name=payload.target_name,
        change_id=change_id,
        operator=identity.username,
    )
    return to_relation_item(change)


@router.post(
    "/{change_id}/status",
    response_model=RelationItem,
    summary="推进关系审核状态",
    description="submit → approve/reject → publish → unpublish；publish 前校验两端节点。",
    dependencies=GUARDS,
)
def change_relation_status(
    change_id: str,
    payload: StatusActionRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> RelationItem:
    change = request.app.state.container.mgmt_change_relation_status.execute(
        change_id, payload.action, note=payload.note, operator=identity.username
    )
    return to_relation_item(change)


@router.delete(
    "/{change_id}",
    status_code=204,
    summary="删除关系",
    description=(
        "关系管理统一删除变更单与图谱：任意状态都可删除；"
        "已发布关系会先从图谱删除对应边，不影响两端节点。"
    ),
    dependencies=GUARDS,
)
def delete_relation(
    change_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_delete_relation.execute(
        change_id, operator=identity.username
    )
    return Response(status_code=204)
