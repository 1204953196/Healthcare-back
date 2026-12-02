"""知识变更接口：提交—审核—发布状态机。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.mappers import to_knowledge_item
from app.contexts.management.interfaces.http.schemas import (
    KnowledgeBatchRequest,
    KnowledgeImportError,
    KnowledgeImportResult,
    KnowledgeItem,
    KnowledgeList,
    KnowledgePayload,
    StatusActionRequest,
)

router = APIRouter(prefix="/knowledge", tags=["管理后台·知识"])

GUARDS = [Depends(require_admin), Depends(require_management_storage)]


@router.get(
    "",
    response_model=KnowledgeList,
    summary="知识变更单列表",
    dependencies=GUARDS,
)
def list_knowledge(
    request: Request,
    status: str = Query(default="", description="draft/pending_review/approved/published/rejected"),
    keyword: str = Query(default="", max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
) -> KnowledgeList:
    items = request.app.state.container.mgmt_list_knowledge.execute(
        status=status, keyword=keyword, limit=limit
    )
    mapped = [to_knowledge_item(item) for item in items]
    return KnowledgeList(total=len(mapped), items=mapped)


@router.post(
    "",
    response_model=KnowledgeItem,
    status_code=201,
    summary="新建知识变更草稿",
    dependencies=GUARDS,
)
def create_knowledge(
    payload: KnowledgePayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> KnowledgeItem:
    change = request.app.state.container.mgmt_save_knowledge.execute(
        label=payload.label,
        name=payload.name,
        properties=payload.properties,
        relations=[item.model_dump() for item in payload.relations],
        operator=identity.username,
    )
    return to_knowledge_item(change)


@router.post(
    "/import",
    response_model=KnowledgeImportResult,
    status_code=201,
    summary="批量导入知识变更草稿",
    description="逐条校验并创建草稿，失败项返回原因，不影响其余条目；只写流程表，不写 Neo4j。",
    dependencies=GUARDS,
)
def import_knowledge(
    payload: KnowledgeBatchRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> KnowledgeImportResult:
    created, errors = request.app.state.container.mgmt_import_knowledge.execute(
        [item.model_dump() for item in payload.items], operator=identity.username
    )
    return KnowledgeImportResult(
        total=len(payload.items),
        created=len(created),
        failed=len(errors),
        items=[to_knowledge_item(change) for change in created],
        errors=[KnowledgeImportError(**error) for error in errors],
    )


@router.patch(
    "/{change_id}",
    response_model=KnowledgeItem,
    summary="编辑知识变更草稿",
    description="仅 draft / rejected 状态可编辑。",
    dependencies=GUARDS,
)
def update_knowledge(
    change_id: str,
    payload: KnowledgePayload,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> KnowledgeItem:
    change = request.app.state.container.mgmt_save_knowledge.execute(
        label=payload.label,
        name=payload.name,
        properties=payload.properties,
        relations=[item.model_dump() for item in payload.relations],
        change_id=change_id,
        operator=identity.username,
    )
    return to_knowledge_item(change)


@router.post(
    "/{change_id}/status",
    response_model=KnowledgeItem,
    summary="推进审核状态",
    description="submit → approve/reject → publish → unpublish；publish 会同步写入 Neo4j。",
    dependencies=GUARDS,
)
def change_status(
    change_id: str,
    payload: StatusActionRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> KnowledgeItem:
    change = request.app.state.container.mgmt_change_status.execute(
        change_id, payload.action, note=payload.note, operator=identity.username
    )
    return to_knowledge_item(change)


@router.delete(
    "/{change_id}",
    status_code=204,
    summary="删除草稿",
    description="仅 draft / rejected 可删除；已提交或已发布需先撤回。",
    dependencies=GUARDS,
)
def delete_knowledge(
    change_id: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_delete_knowledge.execute(
        change_id, operator=identity.username
    )
    return Response(status_code=204)
