"""从 Neo4j 加载实体词典。

只在第一次用到时查一次库，之后走内存。图谱是业务数据，正常不会每分钟新增
两万个疾病名；真要更新，重启服务或调用 refresh() 即可。
"""

from __future__ import annotations

import logging

from app.contexts.consultation.domain.model.entity_dictionary import (
    MIN_NAME_LENGTH,
    EntityDictionary,
)
from app.contexts.consultation.domain.model.qa_type import HealthObject
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

# 图谱里的标签 → 领域对象（主语词典）。
# 厂商也加载进来，但**只作为可识别对象**：分类器把它排除在主语之外
# （question_classifier.UNSUPPORTED_OBJECTS），问答仍以药品为主语查「药品→厂商」。
# 这样「多类实体识别」能覆盖厂商（TC-006），又不会让「北京京丰卡托普利片」
# 这类拼名被误当成问答主语。
LABELS: dict[str, HealthObject] = {
    "Disease": HealthObject.DISEASE,
    "Symptom": HealthObject.SYMPTOM,
    "Drug": HealthObject.DRUG,
    "Food": HealthObject.FOOD,
    "Check": HealthObject.CHECK,
    "Department": HealthObject.DEPARTMENT,
    "Producer": HealthObject.PRODUCER,
}

# 药品名带剂型，用户口语只说主成分（「阿莫西林」而不是「阿莫西林胶囊」）。
# 长剂型必须排在前面：先剥「分散片」再考虑「片」，反过来只剩「阿莫西林分散」。
# 食品不做同样处理——图谱里食品是菜名（「柠檬鹌鹑」），把「柠檬」映射过去
# 等于换了一道菜在答，宁可当作未识别。
DOSE_FORMS: tuple[str, ...] = (
    "干混悬剂",
    "混悬液",
    "分散片",
    "缓释片",
    "控释片",
    "肠溶片",
    "咀嚼片",
    "泡腾片",
    "缓释胶囊",
    "软胶囊",
    "口服液",
    "口服溶液",
    "注射液",
    "注射剂",
    "粉针剂",
    "气雾剂",
    "喷雾剂",
    "滴眼液",
    "滴鼻液",
    "乳膏",
    "软膏",
    "凝胶",
    "糖浆",
    "颗粒",
    "胶囊",
    "滴丸",
    "合剂",
    "洗剂",
    "栓剂",
    "贴剂",
    "片",
    "丸",
    "散",
    "栓",
    "酊",
)

ALIAS_LABELS: frozenset[str] = frozenset({"Drug"})

# 科室标签里混了几类不能当主语的名字，加载时剔除：
#     泛称   内科 / 外科 / 儿科——图谱里几乎没往上挂疾病（0~4 个），认出来也答不了
#     伪科室 肝病 / 减肥——一个是疾病名、一个是健康需求，「肝病怎么治」会被误判成查科室
#     无指向 其他科室 / 其他综合 / 生殖健康——用户不会这样说，也没有对应内容
# 它们作为**答案**展示是没问题的，所以只在加载主语词典时过滤。
EXCLUDED_DEPARTMENTS: frozenset[str] = frozenset(
    {"内科", "外科", "儿科", "肝病", "减肥", "其他科室", "其他综合", "生殖健康"}
)


class Neo4jEntityDictionary:
    def __init__(self, client: Neo4jClient, extra_labels: tuple[str, ...] = ()) -> None:
        self._client = client
        # 后台注册的自定义实体类型（如「疫苗」）。它们没有固定的领域对象，
        # 统一归到 HealthObject.OTHER，按开放式咨询处理（TC-074）。
        self._extra_labels = tuple(label for label in extra_labels if label)
        self._cached: EntityDictionary | None = None

    def load(self) -> EntityDictionary:
        if self._cached is not None:
            return self._cached

        names_by_object: dict[HealthObject, tuple[str, ...]] = {}
        aliases_by_object: dict[HealthObject, dict[str, str]] = {}
        for label, object_type in LABELS.items():
            exclude = EXCLUDED_DEPARTMENTS if object_type is HealthObject.DEPARTMENT else frozenset()
            names = self._load_label(label, exclude)
            names_by_object[object_type] = names
            if label in ALIAS_LABELS:
                aliases = _dose_form_aliases(names)
                if aliases:
                    aliases_by_object[object_type] = aliases

        custom: list[str] = []
        for label in self._extra_labels:
            if label in LABELS:
                continue
            custom.extend(self._load_label(label))
        if custom:
            names_by_object[HealthObject.OTHER] = tuple(dict.fromkeys(custom))

        self._cached = EntityDictionary(
            names_by_object=names_by_object,
            aliases_by_object=aliases_by_object,
        )
        logger.info(
            "实体词典已加载：%s 个名称（科室已剔除 %s 个不宜作主语的名称，"
            "药品另有 %s 个剂型简称）",
            self._cached.size,
            len(EXCLUDED_DEPARTMENTS),
            sum(len(items) for items in aliases_by_object.values()),
        )
        return self._cached

    def refresh(self) -> EntityDictionary:
        """图谱更新后强制重载。"""
        self._cached = None
        return self.load()

    def _load_label(self, label: str, exclude: frozenset[str] = frozenset()) -> tuple[str, ...]:
        # label 来自上面的常量表，不是用户输入，这里拼接是安全的
        rows = self._client.run(
            f"MATCH (n:{label}) WHERE n.name IS NOT NULL RETURN n.name AS name",
        )
        return tuple(row["name"] for row in rows if row.get("name") and row["name"] not in exclude)


def _strip_dose_form(name: str) -> str | None:
    """去掉剂型后缀。剩不到两个字就当作剥不出来（「片」这种药名本身）。"""
    for form in DOSE_FORMS:
        if name.endswith(form) and len(name) - len(form) >= MIN_NAME_LENGTH:
            return name[: -len(form)]
    return None


def _dose_form_aliases(names: tuple[str, ...]) -> dict[str, str]:
    """生成「主成分 → 剂型名」的简称表。

    同一个主成分往往有多个剂型（阿莫西林胶囊 / 颗粒 / 分散片），简称只能指向
    其中一条，取名字最短的那个作代表：它最接近通用名，也不是某个复方制剂。
    """
    known = set(names)
    aliases: dict[str, str] = {}
    for name in names:
        alias = _strip_dose_form(name)
        if alias is None or alias in known:
            continue  # 剥完还是图谱里已有的名字，说明本来就是全名，不用再映射
        current = aliases.get(alias)
        if current is None or (len(name), name) < (len(current), current):
            aliases[alias] = name
    return aliases
