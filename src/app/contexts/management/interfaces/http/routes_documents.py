"""文献管理接口：上传、删除、同步重建索引。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.schemas import DocumentItem, DocumentList, IndexInfo

router = APIRouter(prefix="/documents", tags=["管理后台·文献"])

GUARDS = [Depends(require_admin), Depends(require_management_storage)]


@router.get("", response_model=DocumentList, summary="文献列表", dependencies=GUARDS)
def list_documents(request: Request) -> DocumentList:
    items = request.app.state.container.mgmt_list_documents.execute()
    mapped = [DocumentItem(**item) for item in items]
    return DocumentList(total=len(mapped), items=mapped)


@router.post(
    "",
    response_model=IndexInfo,
    status_code=201,
    summary="上传 PDF 并同步重建索引",
    description="仅接受 PDF，单文件不超过 20 MB。索引失败会回滚文件变更。",
    dependencies=GUARDS,
)
async def upload_document(
    request: Request,
    file: UploadFile = File(...),
    identity: AdminIdentity = Depends(require_admin),
) -> IndexInfo:
    content = await file.read()
    info = request.app.state.container.mgmt_upload_document.execute(
        file.filename or "", content, operator=identity.username
    )
    return IndexInfo(
        version=info["version"],
        chunks=info["chunks"],
        documents=info["documents"],
        built_at=info["built_at"],
    )


@router.delete(
    "/{filename:path}",
    status_code=204,
    summary="删除文献并同步重建索引",
    dependencies=GUARDS,
)
def delete_document(
    filename: str,
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
) -> Response:
    request.app.state.container.mgmt_delete_document.execute(
        filename, operator=identity.username
    )
    return Response(status_code=204)


@router.post(
    "/rebuild-index",
    response_model=IndexInfo,
    summary="手动重建向量索引",
    description="同步执行；成功后清空问答缓存并刷新缓存命名空间。",
    dependencies=GUARDS,
)
def rebuild_index(
    request: Request, identity: AdminIdentity = Depends(require_admin)
) -> IndexInfo:
    info = request.app.state.container.mgmt_rebuild_index.execute(operator=identity.username)
    return IndexInfo(
        version=info["version"],
        chunks=info["chunks"],
        documents=info["documents"],
        built_at=info["built_at"],
    )
