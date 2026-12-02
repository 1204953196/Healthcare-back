"""文献管理用例：列表、上传、删除、同步重建索引。

文件事实源是 docs/；元数据表只记上传信息与最近一次索引结果。
任何文件变化都同步重建 Milvus + manifest，然后清缓存并刷新缓存命名空间。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from app.config import PROJECT_ROOT
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.documents import DocumentIndexer, DocumentRepository
from app.shared.errors import DocumentNotFoundError, IndexRebuildError, InvalidDocumentError

logger = logging.getLogger(__name__)

DOCS_DIR = PROJECT_ROOT / "docs"
MAX_BYTES = 20 * 1024 * 1024


def _safe_name(filename: str) -> str:
    """去掉路径成分，避免上传时写到 docs/ 之外（需求 13.1）。"""
    name = Path(filename).name.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", ".."):
        raise InvalidDocumentError()
    return name


class ListDocuments:
    def __init__(self, repository: DocumentRepository) -> None:
        self._repository = repository

    def execute(self) -> list[dict]:
        return self._repository.list()


class UploadDocument:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, filename: str, content: bytes, operator: str = "admin") -> dict:
        name = _safe_name(filename)
        if not name.lower().endswith(".pdf") or not content or len(content) > MAX_BYTES:
            raise InvalidDocumentError()

        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        path = DOCS_DIR / name
        existed = path.exists()
        previous = path.read_bytes() if existed else None
        path.write_bytes(content)
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            # 索引没建成就回滚文件，避免出现「文件变了但检索不到」的半状态
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(previous)
            logger.exception("上传文献后重建索引失败：%s", name)
            raise IndexRebuildError(detail=str(exc)) from exc

        self._repository.upsert(name, len(content), info["chunks"], info["version"])
        self._on_index_rebuilt(info["version"])
        self._audit.append(
            "document.upload", "document", name,
            {"size_bytes": len(content), "index_version": info["version"], "replaced": existed},
            operator,
        )
        return {"filename": name, "size_bytes": len(content), **info}


class DeleteDocument:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, filename: str, operator: str = "admin") -> None:
        name = _safe_name(filename)
        path = DOCS_DIR / name
        if not path.exists():
            raise DocumentNotFoundError()
        if len(list(DOCS_DIR.glob("*.pdf"))) <= 1:
            raise InvalidDocumentError(
                user_message="至少需要保留一篇文献，如需清空请先在服务器停止文献检索能力。"
            )

        content = path.read_bytes()
        path.unlink()
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            path.write_bytes(content)
            logger.exception("删除文献后重建索引失败：%s", name)
            raise IndexRebuildError(detail=str(exc)) from exc

        self._repository.delete(name)
        self._on_index_rebuilt(info["version"])
        self._audit.append(
            "document.delete", "document", name,
            {"index_version": info["version"]},
            operator,
        )


class RebuildDocumentIndex:
    def __init__(
        self,
        repository: DocumentRepository,
        indexer: DocumentIndexer,
        audit: AuditRepository,
        on_index_rebuilt: Callable[[str], None],
    ) -> None:
        self._repository = repository
        self._indexer = indexer
        self._audit = audit
        self._on_index_rebuilt = on_index_rebuilt

    def execute(self, operator: str = "admin") -> dict:
        try:
            info = self._indexer.rebuild()
        except Exception as exc:
            logger.exception("手动重建索引失败")
            raise IndexRebuildError(detail=str(exc)) from exc

        self._repository.upsert_many(
            [
                {
                    "filename": item["filename"],
                    "size_bytes": item["size_bytes"],
                    "chunks": info["chunks"],
                    "index_version": info["version"],
                }
                for item in self._repository.list()
            ]
        )
        self._on_index_rebuilt(info["version"])
        self._audit.append("document.rebuild_index", "document", "", info, operator)
        return info
