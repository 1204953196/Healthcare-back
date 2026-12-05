"""节点管理用例：节点本身的创建、编辑、删除、查询、属性维护与状态流转。"""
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
from app.contexts.management.domain.model.node_change import NodeChange
from app.contexts.management.domain.port.config import AuditRepository
from app.contexts.management.domain.port.graph import GraphEditor
from app.contexts.management.domain.port.node import NodeChangeRepository, NodePublisher
from app.contexts.management.domain.port.relation import RelationChangeRepository
from app.contexts.management.domain.service.node_validator import validate_node_payload
from app.contexts.management.domain.service.review_flow import next_status
from app.shared.errors import (
    AppError,
    InvalidKnowledgePayloadError,
    InvalidKnowledgeTransitionError,
    KnowledgeChangeNotFoundError,
    NodeNameConflictError,
)

logger = logging.getLogger(__name__)


class ListNodes:
    def __init__(self, repository: NodeChangeRepository) -> None:
        self._repository = repository

    def execute(
        self,
        status: str = "",
        keyword: str = "",
        limit: int = 20,
        offset: int = 0,
        label: str = "",
    ) -> list[NodeChange]:
        if offset:
            return self._repository.list(
                status=status, keyword=keyword, label=label, limit=limit, offset=offset
            )
        return self._repository.list(
            status=status, keyword=keyword, label=label, limit=limit
        )

    def count(self, status: str = "", keyword: str = "", label: str = "") -> int:
        """总数由仓储单独统计；旧仓储没有 count 时返回 0，由接口回退到已加载条数。"""
        counter = getattr(self._repository, "count", None)
        return int(counter(status=status, keyword=keyword, label=label)) if counter else 0


class SaveNode:
    """新建或修改节点草稿；已提交 / 已发布的节点不允许直接改内容。"""

    def __init__(self, repository: NodeChangeRepository, audit: AuditRepository, registry=None) -> None:
        self._repository = repository
        self._audit = audit
        # 本体注册表：决定允许哪些标签与属性。None 时用进程内默认注册表。
        self._registry = registry

    def execute(
        self,
        label: str,
        name: str,
        properties: dict | None,
        change_id: str = "",
        operator: str = "admin",
    ) -> NodeChange:
        try:
            clean_label, clean_name, clean_properties = validate_node_payload(
                label, name, properties, self._registry
            )
        except (ValueError, TypeError) as exc:
            raise InvalidKnowledgePayloadError(detail=str(exc)) from exc

        now = datetime.now()
        if change_id:
            node = self._repository.get(change_id)
            if node is None:
                raise KnowledgeChangeNotFoundError()
            if node.status not in (STATUS_DRAFT, STATUS_REJECTED):
                raise InvalidKnowledgeTransitionError(
                    detail=f"状态 {node.status} 的节点变更不允许编辑"
                )
            action = "node.update"
        else:
            node = None
            action = "node.create"

        if self._repository.find_by_label_name(
            clean_label, clean_name, exclude_change_id=change_id
        ):
            raise NodeNameConflictError()

        if node is None:
            node = NodeChange(
                change_id=uuid.uuid4().hex,
                label=clean_label,
                name=clean_name,
                properties=clean_properties,
                created_by=operator,
                created_at=now,
                updated_at=now,
            )
        else:
            node.label = clean_label
            node.name = clean_name
            node.properties = clean_properties
            node.review_note = ""

        self._repository.save(node)
        self._audit.append(action, "node", node.change_id, {"name": node.name}, operator)
        return node


class ImportNodes:
    """批量导入节点草稿：逐条校验，单条失败不阻断其余条目。"""

    def __init__(self, save: SaveNode) -> None:
        self._save = save
    def execute(self, items: list[dict], operator: str = "admin") -> tuple[list[NodeChange], list[dict]]:
        created: list[NodeChange] = []
        errors: list[dict] = []
        for row, item in enumerate(items, start=1):
            name = str(item.get("name", "") or "").strip() if isinstance(item, dict) else ""
            try:
                node = self._save.execute(
                    label=item["label"],
                    name=item["name"],
                    properties=item.get("properties"),
                    operator=operator,
                )
            except AppError as exc:
                errors.append({"row": row, "name": name, "message": exc.user_message})
                continue
            except (KeyError, TypeError, ValueError) as exc:
                errors.append({"row": row, "name": name, "message": str(exc)[:512]})
                continue
            created.append(node)
        return created, errors


class ChangeNodeStatus:
    """节点状态机；发布 / 撤回只同步节点本身到 Neo4j。"""

    def __init__(
        self,
        repository: NodeChangeRepository,
        publisher: NodePublisher,
        audit: AuditRepository,
        invalidate_cache: Callable[[], None],
        on_graph_changed: Callable[[], None] | None = None,
        on_dictionary_refresh: Callable[[], None] | None = None,
    ) -> None:
        self._repository = repository
        self._publisher = publisher
        self._audit = audit
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed
        # 实体词典是问答侧的长期缓存：发布/撤回后必须刷新，否则新节点名
        # 要等重启才能被识别（TC-054）。
        self._on_dictionary_refresh = on_dictionary_refresh

    def execute(
        self, change_id: str, action: str, note: str = "", operator: str = "admin"
    ) -> NodeChange:
        node = self._repository.get(change_id)
        if node is None:
            raise KnowledgeChangeNotFoundError()

        try:
            target = next_status(node.status, action)
        except ValueError as exc:
            raise InvalidKnowledgeTransitionError(detail=str(exc)) from exc

        if action == "publish":
            try:
                self._publisher.publish(node)
            except Exception as exc:
                logger.exception("节点发布失败：%s/%s", node.label, node.name)
                raise InvalidKnowledgePayloadError(
                    user_message="节点发布失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc
        elif action == "unpublish":
            try:
                self._publisher.unpublish(node)
            except Exception as exc:
                logger.exception("节点撤回失败：%s/%s", node.label, node.name)
                raise InvalidKnowledgePayloadError(
                    user_message="节点撤回失败，请检查图谱连接后重试。", detail=str(exc)
                ) from exc

        node.status = target
        node.review_note = note[:512]
        node.published_at = datetime.now() if action == "publish" else None
        self._repository.save(node)

        if action in ("publish", "unpublish"):
            self._invalidate_cache()
            if self._on_graph_changed is not None:
                self._on_graph_changed()
            self._refresh_dictionary()

        self._audit.append(
            f"node.{action}",
            "node",
            node.change_id,
            {"name": node.name, "status": target, "note": node.review_note},
            operator,
        )
        return node

    def _refresh_dictionary(self) -> None:
        """刷新问答侧实体词典。

        失败只告警，不回滚已成功的发布：节点已经进图谱，词典晚一点刷新
        （或下次启动）仍会生效；让发布接口因此报错反而更糟。
        """
        if self._on_dictionary_refresh is None:
            return
        try:
            self._on_dictionary_refresh()
        except Exception:
            logger.exception("发布后刷新实体词典失败，新节点名可能暂时无法被识别")


class DeleteNode:
    """删除节点变更单。

    节点管理统一了「变更单」和「图谱」两类来源，删除动作也统一：
    草稿 / 待审 / 已通过 / 已驳回直接删流程记录；已发布节点还要先从图谱撤回，
    并一并清理引用它的关系变更单，避免留下无法发布、也无法解释的悬空数据。
    """

    def __init__(
        self,
        repository: NodeChangeRepository,
        audit: AuditRepository,
        graph_editor: GraphEditor | None = None,
        relation_changes: RelationChangeRepository | None = None,
        invalidate_cache: Callable[[], None] | None = None,
        on_graph_changed: Callable[[], None] | None = None,
        on_dictionary_refresh: Callable[[], None] | None = None,
    ) -> None:
        self._repository = repository
        self._audit = audit
        self._graph_editor = graph_editor
        self._relation_changes = relation_changes
        self._invalidate_cache = invalidate_cache
        self._on_graph_changed = on_graph_changed
        self._on_dictionary_refresh = on_dictionary_refresh

    def execute(self, change_id: str, operator: str = "admin") -> None:
        node = self._repository.get(change_id)
        if node is None:
            raise KnowledgeChangeNotFoundError()

        if node.status == STATUS_PUBLISHED and self._graph_editor is not None:
            try:
                # 图谱删除使用 DETACH DELETE，incident 边由存储层级联清理。
                self._graph_editor.delete_node_by_ref(node.label, node.name)
            except Exception as exc:
                logger.exception("删除已发布节点时撤回图谱节点失败：%s/%s", node.label, node.name)
                raise InvalidKnowledgePayloadError(
                    user_message="节点从图谱删除失败，请检查图谱连接后重试。",
                    detail=str(exc),
                ) from exc

        # 相关关系一并删除：既包括已发布的边对应的变更单，也包括草稿 / 待审记录。
        if self._relation_changes is not None:
            self._relation_changes.delete_by_endpoint(node.label, node.name)

        self._repository.delete(change_id)

        if node.status == STATUS_PUBLISHED:
            if self._invalidate_cache is not None:
                self._invalidate_cache()
            if self._on_graph_changed is not None:
                self._on_graph_changed()
            if self._on_dictionary_refresh is not None:
                try:
                    self._on_dictionary_refresh()
                except Exception:
                    logger.exception("删除节点后刷新实体词典失败，旧名称可能暂时仍可被识别")

        self._audit.append(
            "node.delete",
            "node",
            change_id,
            {"name": node.name, "label": node.label, "status": node.status},
            operator,
        )

