"""管理端本体（知识类型）接口：新增实体类型不再需要改代码（TC-074）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import (
    CreateOntologyLabelRequest,
    OntologyLabelItem,
    OntologyLabelList,
)

router = APIRouter(prefix="/ontology", tags=["管理后台·本体"])


@router.get(
    "/labels",
    response_model=OntologyLabelList,
    summary="已注册的知识类型",
    description="内置 7 类 + 后台注册的扩展类型；扩展类型可直接用于节点创建。",
    dependencies=[Depends(require_permission("knowledge.nodes"))],
)
def list_labels(request: Request) -> OntologyLabelList:
    items = request.app.state.container.mgmt_list_ontology_labels.execute()
    return OntologyLabelList(total=len(items), items=[OntologyLabelItem(**item) for item in items])


@router.post(
    "/labels",
    response_model=OntologyLabelItem,
    status_code=201,
    summary="注册新的知识类型",
    description="例如新增「疫苗」实体类型；注册后立即生效，写入 configs/ontology.json。",
    dependencies=[Depends(require_permission("knowledge.nodes"))],
)
def register_label(
    payload: CreateOntologyLabelRequest,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> OntologyLabelItem:
    item = request.app.state.container.mgmt_register_ontology_label.execute(
        label=payload.label,
        display_name=payload.display_name,
        properties=payload.properties,
        operator=identity.username,
    )
    return OntologyLabelItem(**item)
