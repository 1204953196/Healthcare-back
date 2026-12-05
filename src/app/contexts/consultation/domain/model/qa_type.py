"""问答类型（QaType）——领域词汇表。

需求文档第 9 章定义了 18 类固定问答。这里把它们落成枚举，每类都标明
「以什么为主语查什么」，这样上层不用再背字符串。
另加两类需求未列出的：
  - 「药品—厂商」：图谱补上药品→厂商归属关系后即可作答；
  - 「症状—处理建议」：用户问「XX 了怎么办」时的组合作答（疾病清单 + 就诊科室）。

注意：这里不出现任何 Cypher、关系名、表名。图谱长什么样属于基础设施层的事，
领域只负责说清「我要查什么」。
"""

from __future__ import annotations

from enum import Enum


class HealthObject(str, Enum):
    """系统能识别的大健康对象（需求 FR-002）。"""

    DISEASE = "疾病"
    SYMPTOM = "症状"
    DRUG = "药品"
    FOOD = "食品"
    CHECK = "检查项目"
    DEPARTMENT = "科室"
    PRODUCER = "药品厂商"
    # 后台注册的自定义实体类型（如「疫苗」）统一落到这里：能识别、能进检索，
    # 但暂时没有固定问答映射，按开放式咨询处理（TC-074）。
    OTHER = "其他实体"


class QaType(str, Enum):
    """固定问答类型。值即中文类型名，便于日志与前端展示。"""

    # —— 疾病视角 (10 类) ——
    DISEASE_SYMPTOM = "疾病—症状"
    DISEASE_CAUSE = "疾病—病因"
    DISEASE_PREVENT = "疾病—预防"
    DISEASE_CURE_LASTTIME = "疾病—治疗周期"
    DISEASE_CURE_WAY = "疾病—治疗方式"
    DISEASE_CURE_PROB = "疾病—治愈相关"
    DISEASE_EASY_GET = "疾病—易感人群"
    DISEASE_DESC = "疾病—描述"
    DISEASE_ACOMPANY = "疾病—并发症"

    # —— 饮食视角 (4 类) ——
    DISEASE_DO_EAT = "疾病—宜吃食品"
    DISEASE_NO_EAT = "疾病—忌吃食品"
    FOOD_RECOMMEND_DISEASE = "食品—推荐疾病"
    FOOD_LIMIT_DISEASE = "食品—限制疾病"

    # —— 药品视角 (3 类) ——
    DISEASE_DRUG = "疾病—药品"
    DRUG_TO_DISEASE = "药品—疾病"
    DRUG_TO_PRODUCER = "药品—厂商"

    # —— 检查视角 (2 类) ——
    DISEASE_CHECK = "疾病—检查"
    CHECK_TO_DISEASE = "检查—疾病"

    # —— 就诊科室视角 (2 类) ——
    DISEASE_DEPARTMENT = "疾病—科室"
    DEPARTMENT_TO_DISEASE = "科室—疾病"

    # —— 反向：症状指向疾病 (1 类) ——
    SYMPTOM_TO_DISEASE = "症状—疾病"

    # —— 症状视角：处理建议 (1 类) ——
    # 需求 18 类里没有这一类，但「口腔溃疡了怎么办」是用户最常问的一句话。
    # 图谱没有「处理建议」字段，只有「症状→疾病」和「疾病→科室」，
    # 所以它不是单字段查询，而是组合作答：可能相关的疾病 + 建议就诊科室。
    # 语义边界：只做信息整理与就诊指引，不给诊断、剂量或处方。
    SYMPTOM_ADVICE = "症状—处理建议"

    # —— 非固定类型 ——
    OPEN_QUESTION = "开放式咨询"
    UNKNOWN = "未识别"

    @property
    def is_fixed(self) -> bool:
        """是否属于固定问答（图谱可直接作答）。

        固定类型可以由图谱直接回答；开放式问题才需要走文献检索 + 生成。
        """
        return self not in {QaType.OPEN_QUESTION, QaType.UNKNOWN}


# 每类问答的「主语对象 → 目标对象」。
# 用它把「问题里识别到的是哪个对象」和「用户想要什么」对齐，
# 避免在同一张表里塞 if-else。
TARGET_OBJECT: dict[QaType, tuple[HealthObject, HealthObject | None]] = {
    QaType.DISEASE_SYMPTOM: (HealthObject.DISEASE, HealthObject.SYMPTOM),
    QaType.DISEASE_CAUSE: (HealthObject.DISEASE, None),
    QaType.DISEASE_PREVENT: (HealthObject.DISEASE, None),
    QaType.DISEASE_CURE_LASTTIME: (HealthObject.DISEASE, None),
    QaType.DISEASE_CURE_WAY: (HealthObject.DISEASE, None),
    QaType.DISEASE_CURE_PROB: (HealthObject.DISEASE, None),
    QaType.DISEASE_EASY_GET: (HealthObject.DISEASE, None),
    QaType.DISEASE_DESC: (HealthObject.DISEASE, None),
    QaType.DISEASE_ACOMPANY: (HealthObject.DISEASE, HealthObject.DISEASE),
    QaType.DISEASE_DO_EAT: (HealthObject.DISEASE, HealthObject.FOOD),
    QaType.DISEASE_NO_EAT: (HealthObject.DISEASE, HealthObject.FOOD),
    QaType.FOOD_RECOMMEND_DISEASE: (HealthObject.FOOD, HealthObject.DISEASE),
    QaType.FOOD_LIMIT_DISEASE: (HealthObject.FOOD, HealthObject.DISEASE),
    QaType.DISEASE_DRUG: (HealthObject.DISEASE, HealthObject.DRUG),
    QaType.DRUG_TO_DISEASE: (HealthObject.DRUG, HealthObject.DISEASE),
    QaType.DRUG_TO_PRODUCER: (HealthObject.DRUG, HealthObject.PRODUCER),
    QaType.DISEASE_CHECK: (HealthObject.DISEASE, HealthObject.CHECK),
    QaType.CHECK_TO_DISEASE: (HealthObject.CHECK, HealthObject.DISEASE),
    QaType.DISEASE_DEPARTMENT: (HealthObject.DISEASE, HealthObject.DEPARTMENT),
    QaType.DEPARTMENT_TO_DISEASE: (HealthObject.DEPARTMENT, HealthObject.DISEASE),
    QaType.SYMPTOM_TO_DISEASE: (HealthObject.SYMPTOM, HealthObject.DISEASE),
    # 处理建议没有单一目标对象：疾病清单 + 科室都是它的组成部分，
    # 由组合查询自行取用，这里只声明主语是症状。
    QaType.SYMPTOM_ADVICE: (HealthObject.SYMPTOM, None),
}
