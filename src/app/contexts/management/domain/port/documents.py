"""文献元数据与索引端口。"""
from __future__ import annotations

from typing import Protocol


class DocumentRepository(Protocol):
    def list(self) -> list[dict]:
        """元数据表中的文献名称与信息；是否展示由向量库收录结果决定。"""
        ...

    def list_paginated(
        self, offset: int = 0, limit: int = 20, doc_ids: set[str] | None = None
    ) -> list[dict]:
        """服务端分页；doc_ids 由向量库提供，在分页前滤掉未入库的文献。可选能力。"""
        ...

    def count(self, doc_ids: set[str] | None = None) -> int:
        """与 list_paginated 同条件的总数。可选能力。"""
        ...

    def get(self, filename: str) -> dict | None:
        ...

    def get_by_doc_id(self, doc_id: str) -> dict | None:
        """按向量库文档标识定位文献，可选能力。"""
        ...

    def upsert(self, filename: str, size_bytes: int, chunks: int, index_version: str) -> None:
        ...

    def upsert_many(self, items: list[dict]) -> None:
        """批量写入索引结果；重建索引时一次往返写完所有文献。"""
        ...

    def delete(self, filename: str) -> None:
        ...

    def sync_index(self, info: dict) -> None:
        """把一次索引重建结果写入 MySQL：文献元数据、切片映射、索引版本。

        可选能力：未实现该方法的仓储（如测试替身）由用例层回退到旧路径。
        """
        ...

    def query_by_metadata(
        self,
        *,
        title: str = "",
        author: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 100,
        offset: int = 0,
        doc_ids: set[str] | None = None,
    ) -> list[dict]:
        """按元数据条件查询文献，可选能力。"""
        ...

    def count_by_metadata(
        self,
        *,
        title: str = "",
        author: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        doc_ids: set[str] | None = None,
    ) -> int:
        """与 query_by_metadata 同条件的总数。可选能力。"""
        ...


class DocumentIndexer(Protocol):
    def rebuild(self) -> dict:
        """用配置源目录当前文件同步重建向量索引，返回版本、切片数、文献数。"""
        ...

    def indexed_documents(self) -> set[str]:
        """向量库里实际存在的文献名（不含扩展名），供管理端列表校验。"""
        ...

    def indexed_document_ids(self) -> set[str]:
        """向量库里实际存在的 doc_id，供管理端在分页前过滤。

        可选能力：未实现的索引器由用例层退回按文献名过滤。
        """
        ...

    def describe(self) -> dict:
        """当前索引概况（来自 manifest）。"""
        ...

    def list_chunks(self, doc_id: str) -> list[dict]:
        """从向量库读取单篇文献的切片正文，可选能力。"""
        ...
