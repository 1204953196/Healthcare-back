"""知识管理共享契约。

这里只放两个子模块（节点管理、关系管理）共同遵守的词汇表和值对象：
标签白名单、关系类型白名单、属性白名单、审核状态、节点引用。
节点模块和关系模块都不拥有对方的业务数据，唯一的数据耦合点是 NodeRef——
关系只能引用「已存在或即将创建的节点」，不能携带节点属性。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 节点标签白名单。与 consultation/infrastructure/neo4j_knowledge.py 的查询形状一致。
LABELS: tuple[str, ...] = (
    "Disease",
    "Symptom",
    "Drug",
    "Food",
    "Check",
    "Department",
    "Producer",
)

@dataclass(frozen=True)
class RelationSchema:
    """本体中的一条关系：谁能指向谁，以及给用户看的语义名称。

    只写目标标签是不够的：那会让 Food-[:do_eat]->Food 这类边通过校验，
    语义上变成「食品吃食品」。源、目标两端都必须由本体约束。
    """

    source_labels: frozenset[str]
    target_label: str
    display_name: str
    description: str


# 纳入本体的关系。Cypher 里的关系名沿用数据侧历史命名，避免改库；
# 展示与校验一律以这里的语义定义为准。
RELATION_SCHEMAS: dict[str, RelationSchema] = {
    "has_symptom": RelationSchema(
        frozenset({"Disease"}), "Symptom", "症状", "疾病表现出的症状"
    ),
    "recommand_drug": RelationSchema(
        frozenset({"Disease"}), "Drug", "推荐药品", "疾病推荐使用的药品"
    ),
    "command_drug": RelationSchema(
        frozenset({"Disease"}), "Drug", "常用药品", "疾病常用的药品"
    ),
    "do_eat": RelationSchema(
        frozenset({"Disease"}),
        "Food",
        "宜吃食品",
        "疾病适宜或推荐食用的食品；数据侧历史关系名 do_eat，语义为「宜吃」",
    ),
    "recommand_eat": RelationSchema(
        frozenset({"Disease"}),
        "Food",
        "推荐食谱",
        "疾病推荐的食谱类食品；与 do_eat 一起构成「推荐侧」，问答侧合并消费（TC-020）",
    ),
    "no_eat": RelationSchema(
        frozenset({"Disease"}), "Food", "忌吃食品", "疾病应避免食用的食品"
    ),
    "need_check": RelationSchema(
        frozenset({"Disease"}), "Check", "检查项目", "疾病需要做的检查"
    ),
    "belongs_to": RelationSchema(
        frozenset({"Disease"}), "Department", "就诊科室", "疾病对应的就诊科室"
    ),
    "acompany_with": RelationSchema(
        frozenset({"Disease"}), "Disease", "并发症", "疾病可能伴随的其他疾病"
    ),
    "produced_by": RelationSchema(
        frozenset({"Drug"}), "Producer", "生产厂商", "药品的生产厂商"
    ),
}

# 兼容既有调用方：只保留「关系类型 → 目标标签」的派生视图，不再作为唯一约束。
RELATION_TARGETS: dict[str, str] = {
    name: schema.target_label for name, schema in RELATION_SCHEMAS.items()
}

# 明确排除：原始图谱里有，但不满足本体的语义或数据质量要求。
# drugs_of 的数据已标记为坏（全部为自指边）；recommand_eat 自 V1.1 起纳入本体，
# 作为「推荐侧」与 do_eat 合并参与问答（TC-020）。
EXCLUDED_RELATION_TYPES: frozenset[str] = frozenset({"drugs_of"})


def allowed_source_labels(relation_type: str) -> frozenset[str]:
    schema = RELATION_SCHEMAS.get(relation_type)
    return schema.source_labels if schema else frozenset()


def is_valid_relation(
    relation_type: str,
    source_labels: tuple[str, ...] | list[str] | set[str],
    target_labels: tuple[str, ...] | list[str] | set[str],
) -> bool:
    """按本体校验一条边的类型和两端标签；图谱实况读取也复用这个判断。"""
    schema = RELATION_SCHEMAS.get(relation_type)
    if schema is None:
        return False
    return bool(
        schema.source_labels.intersection(source_labels)
        and schema.target_label in target_labels
    )

# 疾病节点上的文本字段，键名与图谱属性一致。
DISEASE_PROPERTIES: tuple[str, ...] = (
    "desc",
    "cause",
    "prevent",
    "cure_lasttime",
    "cure_way",
    "cure_prob",
    "easy_get",
)

STATUS_DRAFT = "draft"
STATUS_PENDING = "pending_review"
STATUS_APPROVED = "approved"
STATUS_PUBLISHED = "published"
STATUS_REJECTED = "rejected"

STATUSES: tuple[str, ...] = (
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_PUBLISHED,
    STATUS_REJECTED,
)


def allowed_properties(label: str, registry=None) -> tuple[str, ...]:
    """按标签返回可维护的属性字段。

    属性白名单的唯一事实来源是本体注册表（内置 7 类 + 后台注册的类型，TC-074）；
    注册表里没有的标签返回空元组，由调用方按「不允许」处理。
    """
    if registry is not None:
        return tuple(registry.allowed_properties(label))
    # 延迟导入：knowledge 是共享契约，不能反向依赖管理端领域模型的加载顺序
    from app.contexts.management.domain.model.ontology import get_default_registry

    return tuple(get_default_registry().allowed_properties(label))


@dataclass(frozen=True)
class NodeRef:
    """节点引用：关系模块对节点模块的唯一依赖。"""

    label: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"label": self.label, "name": self.name}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NodeRef":
        return cls(label=str(raw.get("label", "")), name=str(raw.get("name", "")))
