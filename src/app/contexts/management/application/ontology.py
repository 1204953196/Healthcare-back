"""本体（知识类型）管理用例：查看已注册类型、注册新类型（TC-074）。"""
from __future__ import annotations

from app.contexts.management.domain.model.ontology import OntologyRegistry
from app.contexts.management.domain.port.config import AuditRepository
from app.shared.errors import InvalidKnowledgePayloadError

class ListOntologyLabels:
    def __init__(self, registry: OntologyRegistry) -> None:
        self._registry = registry

    def execute(self) -> list[dict]:
        return self._registry.describe()


class RegisterOntologyLabel:
    """注册一个新的节点类型，登记后立即可用于节点创建，无需改代码或重启。"""

    def __init__(self, registry: OntologyRegistry, audit: AuditRepository) -> None:
        self._registry = registry
        self._audit = audit

    def execute(
        self,
        label: str,
        display_name: str = "",
        properties: tuple[str, ...] | list[str] | None = None,
        operator: str = "admin",
    ) -> dict:
        try:
            item = self._registry.add(label, display_name, properties)
        except ValueError as exc:
            raise InvalidKnowledgePayloadError(detail=str(exc)) from exc
        except OSError as exc:
            # 配置文件不可写：这是部署问题，不能把 traceback 暴露给管理端
            raise InvalidKnowledgePayloadError(
                user_message="类型注册失败：配置目录不可写，请联系管理员。",
                detail=str(exc),
            ) from exc

        self._audit.append(
            "ontology.label_created",
            "ontology",
            item.label,
            {"display_name": item.display_name, "properties": list(item.properties)},
            operator,
        )
        return item.to_dict()
