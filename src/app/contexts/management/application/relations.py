"""关系管理用例：关系的建立、修改、删除、查询与状态流转。

与节点模块的唯一交互：发布前通过 NodeLookup 确认两端节点已在图谱中。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Callable

from app.contexts.management.domain.model.knowledge import (
    STATUS_DRAFT,
    STATUS_PUBLISHED,
    STATUS_REJECTED,
)
from app.contexts.management.domain.model.relation_change import RelationChange
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.graph import GraphEditor
from app.contexts.management.domain.port.node import NodeLookup
from app.contexts.management.domain.port.relation import (
    RelationChangeRepository,
    RelationPublisher,
)
from app.contexts.management.domain.service.relation_validator import validate_relation_payload
from app.contexts.management.domain.service.review_flow import next_status
from app.shared.errors import (
    AppError,
    InvalidKnowledgePayloadError,
    InvalidKnowledgeTransitionError,
    KnowledgeChangeNotFoundError,
)

logger = logging.getLogger(__name__)


class ListRelations:
    def __init__(self, repository: RelationChangeRepository) -> None:
        self._repository = repository

    def execute(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[RelationChange]:
        params = {
            "status": status,
            "keyword": keyword,
            "source_label": source_label,
            "relation_type": relation_type,
            "limit": limit,
        }
        if offset:
            return self._repository.list(**params, offset=offset)
        return self._repository.list(**params)

    def count(
        self,
        status: str = "",
        keyword: str = "",
        source_label: str = "",
        relation_type: str = "",
    ) -> int:
        """总数由仓储单独统计；旧仓储没有 count 时返回 0，由接口回退到已加载条数。"""
        counter = getattr(self._repository, "count", None)
        if not counter:
            return 0
        return int(
            counter(
                status=status,
                keyword=keyword,
                source_label=source_label,
                relation_type=relation_type,
            )
        )


class SaveRelation:
    """新建或修改关系草稿；已提交 / 已发布的关系不允许直接改内容。"""

    def __init__(self, repository: RelationChangeRepository, audit: AuditRepository) -> None:
        self._repository = repository
        self._audit = audit

    def execute(
        self,
        source_label: str,
        source_name: str,
        type: str,
        target_label: str,
        target_name: str,
        change_id: str = "",
        operator: str = "admin",
    ) -> RelationChange:
        try:
            source, clean_type, target = validate_relation_payload(
                source_label, source_name, type, target_label, target_name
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
                    detail=f"状态 {change.status} 的关系变更不允许编辑"
                )
            change.source = source
            change.type = clean_type
            change.target = target
            change.review_note = ""
            action = "relation.update"
        else:
            change = RelationChange(
                change_id=uuid.uuid4().hex,
                source=source,
                type=clean_type,
                target=target,
                created_by=operator,
                created_at=now,
                updated_at=now,
            )
            action = "relation.create"

        self._repository.save(change)
        self._audit.append(
            action,
            "relation",
            change.change_id,
            {"source": source.name, "type": clean_type, "target": target.name},
            operator,
        )
        return change


class ImportRelations:
    """批量导入关系草稿：逐条校验，单条失败不阻断其余条目。"""

    def __init__(self, save: SaveRelation) -> None:
        self._save = save

    def execute(self, items: list[dict], operator: str = "admin") -> tuple[list[RelationChange], list[dict]]:
        created: list[RelationChange] = []
        errors: list[dict] = []
        for row, item in enumerate(items, start=1):
            name = str(item.get("source_name", "") or "").strip() if isinstance(item, dict) else ""
            try:
                change = self._save.execute(
                    source_label=item["source_label"],
                    source_name=item["source_name"],
                    type=item["type"],
                    target_label=item.get("target_label", ""),
                    target_name=item["target_name"],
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


class ChangeRelationStatus:
    """关系状态机；发布前通过 NodeLookup 校验两端节点存在。"""

    def __init__(
        self,
        repository: RelationChangeRepository,
        publisher: RelationPublisher,
        nodes: NodeLookup,
        audit: AuditRepository,
        invalidate_cache: Callable[[], None],
        on_graph_changed: Callable[[], None] | None = None,
    ) -> None:
        self._repository = repository
        self._publisher = publisher
        self._nodes = nodes
        self._audit = audit
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed

    def execute(
        self, change_id: str, action: str, note: str = "", operator: str = "admin"
    ) -> RelationChange:
        change = self._repository.get(change_id)
        if change is None:
            raise KnowledgeChangeNotFoundError()

        try:
            target = next_status(change.status, action)
        except ValueError as exc:
            raise InvalidKnowledgeTransitionError(detail=str(exc)) from exc

        if action == "publish":
            missing = [
                ref for ref in (change.source, change.target) if not self._nodes.exists(ref)
            ]
            if missing:
                detail = "、".join(f"{ref.label}/{ref.name}" for ref in missing)
                raise InvalidKnowledgePayloadError(
                    user_message="关系发布失败：请先发布源节点与目标节点。",
                    detail=f"节点尚未发布到图谱：{detail}",
                )
            try:
                self._publisher.publish(change)
            except Exception as exc:
                logger.exception("关系发布失败：%s -> %s", change.source.name, change.target.name)
                raise InvalidKnowledgePayloadError(
                    user_message="关系发布失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc
        elif action == "unpublish":
            try:
                self._publisher.unpublish(change)
            except Exception as exc:
                logger.exception("关系撤回失败：%s -> %s", change.source.name, change.target.name)
                raise InvalidKnowledgePayloadError(
                    user_message="关系撤回失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc

        change.status = target
        change.review_note = note[:512]
        change.published_at = datetime.now() if action == "publish" else None
        self._repository.save(change)

        if action in ("publish", "unpublish"):
            self._invalidate_cache()
            if self._on_graph_changed is not None:
                self._on_graph_changed()

        self._audit.append(
            f"relation.{action}",
            "relation",
            change.change_id,
            {
                "source": change.source.name,
                "type": change.type,
                "target": change.target.name,
                "status": target,
                "note": change.review_note,
            },
            operator,
        )
        return change


class DeleteRelation:
    """删除关系变更单；已发布的关系先从图谱删除对应边。

    关系管理统一了「变更单」和「图谱」两类来源，删除动作对两类来源一致：
    草稿 / 待审 / 已通过 / 已驳回直接删流程记录；已发布关系同时删除图谱里的
    这一条边，并清空问答缓存，避免继续命中旧事实。
    """

    def __init__(
        self,
        repository: RelationChangeRepository,
        audit: AuditRepository,
        graph_editor: GraphEditor | None = None,
        invalidate_cache: Callable[[], None] | None = None,
        on_graph_changed: Callable[[], None] | None = None,
    ) -> None:
        self._repository = repository
        self._audit = audit
        self._graph_editor = graph_editor
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed

    def execute(self, change_id: str, operator: str = "admin") -> None:
        change = self._repository.get(change_id)
        if change is None:
            raise KnowledgeChangeNotFoundError()

        if change.status == STATUS_PUBLISHED and self._graph_editor is not None:
            try:
                self._graph_editor.delete_relation_by_ref(
                    change.source.label,
                    change.source.name,
                    change.type,
                    change.target.label,
                    change.target.name,
                )
            except Exception as exc:
                logger.exception(
                    "删除已发布关系时从图谱撤回失败：%s -> %s",
                    change.source.name,
                    change.target.name,
                )
                raise InvalidKnowledgePayloadError(
                    user_message="关系从图谱删除失败，请检查图谱连接后重试。",
                    detail=str(exc),
                ) from exc

        self._repository.delete(change_id)

        if change.status == STATUS_PUBLISHED:
            if self._invalidate_cache is not None:
                self._invalidate_cache()
            if self._on_graph_changed is not None:
                self._on_graph_changed()

        self._audit.append(
            "relation.delete",
            "relation",
            change_id,
            {
                "source": change.source.name,
                "type": change.type,
                "target": change.target.name,
                "status": change.status,
            },
            operator,
        )

