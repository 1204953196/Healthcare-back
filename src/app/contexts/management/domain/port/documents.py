"""文献元数据与索引端口。"""
from __future__ import annotations

from typing import Protocol


class DocumentRepository(Protocol):
    def list(self) -> list[dict]:
        """docs/ 下的实际文件 + 元数据表的记录合并结果。"""
        ...

    def get(self, filename: str) -> dict | None:
        ...

    def upsert(self, filename: str, size_bytes: int, chunks: int, index_version: str) -> None:
        ...

    def upsert_many(self, items: list[dict]) -> None:
        """批量写入索引结果；重建索引时一次往返写完所有文献。"""
        ...

    def delete(self, filename: str) -> None:
        ...


class DocumentIndexer(Protocol):
    def rebuild(self) -> dict:
        """用 docs/ 当前文件同步重建向量索引，返回版本、切片数、文献数。"""
        ...

    def describe(self) -> dict:
        """当前索引概况（来自 manifest）。"""
        ...
