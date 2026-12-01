"""从 Neo4j 加载实体词典。

只在第一次用到时查一次库，之后走内存。图谱是业务数据，正常不会每分钟新增
两万个疾病名；真要更新，重启服务或调用 refresh() 即可。
"""

from __future__ import annotations

import logging

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.qa_type import HealthObject
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

# 图谱里的标签 → 领域对象。厂商（Producer）暂不加载，原因见 question_classifier
LABELS: dict[str, HealthObject] = {
    "Disease": HealthObject.DISEASE,
    "Symptom": HealthObject.SYMPTOM,
    "Drug": HealthObject.DRUG,
    "Food": HealthObject.FOOD,
    "Check": HealthObject.CHECK,
    "Department": HealthObject.DEPARTMENT,
}

# 科室标签里混了几类不能当主语的名字，加载时剔除：
#     泛称   内科 / 外科 / 儿科——图谱里几乎没往上挂疾病（0~4 个），认出来也答不了
#     伪科室 肝病 / 减肥——一个是疾病名、一个是健康需求，「肝病怎么治」会被误判成查科室
#     无指向 其他科室 / 其他综合 / 生殖健康——用户不会这样说，也没有对应内容
# 它们作为**答案**展示是没问题的，所以只在加载主语词典时过滤。
EXCLUDED_DEPARTMENTS: frozenset[str] = frozenset(
    {"内科", "外科", "儿科", "肝病", "减肥", "其他科室", "其他综合", "生殖健康"}
)


class Neo4jEntityDictionary:
    def __init__(self, client: Neo4jClient) -> None:
        self._client = client
        self._cached: EntityDictionary | None = None

    def load(self) -> EntityDictionary:
        if self._cached is not None:
            return self._cached

        names_by_object: dict[HealthObject, tuple[str, ...]] = {}
        for label, object_type in LABELS.items():
            exclude = EXCLUDED_DEPARTMENTS if object_type is HealthObject.DEPARTMENT else frozenset()
            names_by_object[object_type] = self._load_label(label, exclude)

        self._cached = EntityDictionary(names_by_object=names_by_object)
        logger.info(
            "实体词典已加载：%s 个名称（科室已剔除 %s 个不宜作主语的名称）",
            self._cached.size,
            len(EXCLUDED_DEPARTMENTS),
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
