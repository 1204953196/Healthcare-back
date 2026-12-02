"""知识变更用例：创建、修改、提交、审核、发布、撤回、删除。"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Callable

from app.contexts.management.domain.model.knowledge import (
    STATUS_DRAFT,
    STATUS_REJECTED,
    KnowledgeChange,
)
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.knowledge import (
    KnowledgeChangeRepository,
    KnowledgePublisher,
)
from app.contexts.management.domain.service.knowledge_validator import validate_payload
from app.contexts.management.domain.service.review_flow import next_status
from app.shared.errors import (
    AppError,
    InvalidKnowledgePayloadError,
    InvalidKnowledgeTransitionError,
    KnowledgeChangeNotFoundError,
)

logger = logging.getLogger(__name__)


class ListKnowledge:
    def __init__(self, repository: KnowledgeChangeRepository) -> None:
        self._repository = repository

    def execute(self, status: str = "", keyword: str = "", limit: int = 50) -> list[KnowledgeChange]:
        return self._repository.list(status=status, keyword=keyword, limit=limit)


class SaveKnowledge:
    """新建或修改草稿。已提交 / 已发布的变更单不允许直接改内容。"""

    def __init__(self, repository: KnowledgeChangeRepository, audit: AuditRepository) -> None:
        self._repository = repository
        self._audit = audit

    def execute(
        self,
        label: str,
        name: str,
        properties: dict | None,
        relations: list[dict] | None,
        change_id: str = "",
        operator: str = "admin",
    ) -> KnowledgeChange:
        try:
            clean_label, clean_name, clean_properties, clean_relations = validate_payload(
                label, name, properties, relations
            )
        except (ValueError, TypeError) as exc:
            raise InvalidKnowledgePayloadError(detail=str(exc)) from exc

        now = datetime.now()
        if change_id:
            change = self._repository.get(change_id)
            if change is None:
                raise KnowledgeChangeNotFoundError()
            if change.status not in (STATUS_DRAFT, STATUS_REJECTED):
                raise InvalidKnowledgeTransitionError(
                    detail=f"状态 {change.status} 的知识变更不允许编辑"
                )
            change.label = clean_label
            change.name = clean_name
            change.properties = clean_properties
            change.relations = clean_relations
            change.review_note = ""
            action = "knowledge.update"
        else:
            change = KnowledgeChange(
                change_id=uuid.uuid4().hex,
                label=clean_label,
                name=clean_name,
                properties=clean_properties,
                relations=clean_relations,
                created_by=operator,
                created_at=now,
                updated_at=now,
            )
            action = "knowledge.create"

        self._repository.save(change)
        self._audit.append(action, "knowledge", change.change_id, {"name": change.name}, operator)
        return change


class ImportKnowledge:
    """批量导入草稿：逐条校验，单条失败不阻断其余条目。"""

    def __init__(self, save: SaveKnowledge) -> None:
        self._save = save

    def execute(
        self, items: list[dict], operator: str = "admin"
    ) -> tuple[list[KnowledgeChange], list[dict]]:
        created: list[KnowledgeChange] = []
        errors: list[dict] = []
        for row, item in enumerate(items, start=1):
            name = str(item.get("name", "") or "").strip() if isinstance(item, dict) else ""
            try:
                change = self._save.execute(
                    label=item["label"],
                    name=item["name"],
                    properties=item.get("properties"),
                    relations=item.get("relations"),
                    operator=operator,
                )
            except AppError as exc:
                errors.append({"row": row, "name": name, "message": exc.user_message})
                continue
            except (KeyError, TypeError, ValueError) as exc:
                errors.append({"row": row, "name": name, "message": str(exc)[:512]})
                continue
            created.append(change)
        return created, errors


class ChangeKnowledgeStatus:
    """按状态机推进变更单；发布 / 撤回会同步写入 Neo4j。"""

    def __init__(
        self,
        repository: KnowledgeChangeRepository,
        publisher: KnowledgePublisher,
        audit: AuditRepository,
        invalidate_cache: Callable[[], None],
    ) -> None:
        self._repository = repository
        self._publisher = publisher
        self._audit = audit
        self._invalidate_cache = invalidate_cache

    def execute(self, change_id: str, action: str, note: str = "", operator: str = "admin") -> KnowledgeChange:
        change = self._repository.get(change_id)
        if change is None:
            raise KnowledgeChangeNotFoundError()

        try:
            target = next_status(change.status, action)
        except ValueError as exc:
            raise InvalidKnowledgeTransitionError(detail=str(exc)) from exc

        if action == "publish":
            try:
                self._publisher.publish(
                    change.label, change.name, change.properties, change.relations
                )
            except Exception as exc:
                logger.exception("知识发布失败：%s/%s", change.label, change.name)
                raise InvalidKnowledgePayloadError(
                    user_message="知识发布失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc
        elif action == "unpublish":
            try:
                self._publisher.unpublish(change.label, change.name)
            except Exception as exc:
                logger.exception("知识撤回失败：%s/%s", change.label, change.name)
                raise InvalidKnowledgePayloadError(
                    user_message="知识撤回失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc

        change.status = target
        change.review_note = note[:512]
        change.published_at = datetime.now() if action == "publish" else None
        self._repository.save(change)

        # 发布后答案会变：清缓存，避免咨询人员拿到旧知识的结果。
        if action in ("publish", "unpublish"):
            self._invalidate_cache()

        self._audit.append(
            f"knowledge.{action}",
            "knowledge",
            change.change_id,
            {"name": change.name, "status": target, "note": change.review_note},
            operator,
        )
        return change


class DeleteKnowledge:
    def __init__(
        self,
        repository: KnowledgeChangeRepository,
        audit: AuditRepository,
    ) -> None:
        self._repository = repository
        self._audit = audit

    def execute(self, change_id: str, operator: str = "admin") -> None:
        change = self._repository.get(change_id)
        if change is None:
            raise KnowledgeChangeNotFoundError()
        if change.status not in (STATUS_DRAFT, STATUS_REJECTED):
            raise InvalidKnowledgeTransitionError(
                detail="已提交或已发布的变更单不能直接删除，请先撤回"
            )
        self._repository.delete(change_id)
        self._audit.append("knowledge.delete", "knowledge", change_id, {"name": change.name}, operator)
