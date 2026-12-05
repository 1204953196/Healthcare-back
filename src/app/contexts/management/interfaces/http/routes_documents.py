"""文献管理接口：上传、删除、同步重建索引。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import (
    require_admin,
    require_management_storage,
    require_permission,
)
from app.contexts.management.interfaces.http.schemas import (
    ChunkDetail,
    ChunkList,
    DocumentItem,
    DocumentList,
    IndexInfo,
)

router = APIRouter(prefix="/documents", tags=["管理后台·文献"])

GUARDS = [
    Depends(require_permission("documents")),
    Depends(require_management_storage),
]


@router.get("", response_model=DocumentList, summary="文献列表（服务端分页）", dependencies=GUARDS)
def list_documents(
    request: Request,
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    limit: int = Query(default=20, ge=1, le=200, description="本页条数"),
) -> DocumentList:
    page = request.app.state.container.mgmt_list_documents.execute(offset, limit)
    mapped = [DocumentItem(**item) for item in page["items"]]
    return DocumentList(total=int(page["total"]), items=mapped)


@router.get(
    "/search",
    response_model=DocumentList,
    summary="按元数据查询文献",
    description="按标题、作者、发表年份区间过滤文献元数据。",
    dependencies=GUARDS,
)
def search_documents(
    request: Request,
    title: str = "",
    author: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    offset: int = Query(default=0, ge=0, description="跳过条数"),
    limit: int = Query(default=20, ge=1, le=200, description="本页条数"),
) -> DocumentList:
    page = request.app.state.container.mgmt_query_documents.execute(
        title=title,
        author=author,
        year_from=year_from,
        year_to=year_to,
        offset=offset,
        limit=limit,
    )
    mapped = [DocumentItem(**item) for item in page["items"]]
    return DocumentList(total=int(page["total"]), items=mapped)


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


@router.get(
    "/{doc_id}/chunks",
    response_model=ChunkList,
    summary="文献切片列表",
    description="按关键词或页码定位切片；正文来自向量库，分页返回。",
    dependencies=GUARDS,
)
def list_document_chunks(
    request: Request,
    doc_id: str,
    keyword: str = "",
    page_filter: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> ChunkList:
    result = request.app.state.container.mgmt_list_document_chunks.execute(
        doc_id, keyword=keyword, page_filter=page_filter, page=page, page_size=page_size
    )
    return ChunkList(**result)


@router.get(
    "/{doc_id}/chunks/{chunk_id}",
    response_model=ChunkDetail,
    summary="文献切片详情",
    description="返回切片完整正文、在原文中的位置及相邻切片标识。",
    dependencies=GUARDS,
)
def get_document_chunk(request: Request, doc_id: str, chunk_id: str) -> ChunkDetail:
    result = request.app.state.container.mgmt_list_document_chunks.detail(doc_id, chunk_id)
    return ChunkDetail(**result)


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
