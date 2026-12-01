"""意图规则——纯领域知识，不含任何技术依赖。

需求文档第 10 章的业务规则就落在这张表里：

    10.1.1 出现「不能吃 / 忌口 / 不适合吃」→ 按【限制食品】理解
    10.1.2 出现「吃什么好 / 适合吃 / 推荐」→ 按【推荐食品】理解
    10.2   只给症状没说别的 → 优先给「症状→疾病」
           只给疾病没说别的 → 优先给「疾病描述」

**顺序即优先级**。之所以把「吃什么药」排在「吃什么」前面，是因为前者包含后者，
不先判就会被误判成饮食问题。改这张表的时候请一并想清楚顺位。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType


@dataclass(frozen=True)
class IntentRule:
    """一个意图及其触发词。任一触发词出现即算命中。"""

    qa_type: QaType
    keywords: tuple[str, ...]

    def matches(self, text: str) -> bool:
        return any(word in text for word in self.keywords)


# 以「疾病」为主语：用户在问「去哪看」。
# 这批词单列出来，是因为「什么科」和「什么检查」长得很像、但答案完全不同，
# 集中放一处方便日后调整。
DEPARTMENT_INTENT_KEYWORDS: tuple[str, ...] = (
    "挂什么科",
    "挂哪个科",
    "挂哪科",
    "看什么科",
    "看哪个科",
    "去什么科",
    "什么科室",
    "哪个科室",
    "什么科",
    "哪个科",
    "就诊科",
    "挂号",
)

# 以「疾病」为主语时的意图判定，从上到下依次匹配，命中即停。
DISEASE_INTENT_RULES: tuple[IntentRule, ...] = (
    # 先判药： 「吃什么药」包含「吃什么」，必须抢在饮食规则前面
    IntentRule(QaType.DISEASE_DRUG, ("吃什么药", "什么药", "用什么药", "药品", "药物", "用药", "保健品")),
    # 忌口： 「不能吃」包含「吃」，必须抢在「宜吃」前面
    IntentRule(QaType.DISEASE_NO_EAT, ("不能吃", "不可以吃", "不适合吃", "忌吃", "忌口", "避免吃", "不宜吃", "哪些食物要避免")),
    IntentRule(QaType.DISEASE_DO_EAT, ("吃什么好", "适合吃", "推荐吃", "宜吃", "可以吃", "吃点什么", "吃什么")),
    IntentRule(QaType.DISEASE_CHECK, ("做什么检查", "什么检查", "查什么", "检查项目", "化验", "检查")),
    # 就诊科室： 「挂什么科」「看什么科」跟「做什么检查」是平行的两类问题，
    # 都要抢在「症状」「描述」这些泛问法前面，否则会被当成问病情介绍
    IntentRule(QaType.DISEASE_DEPARTMENT, DEPARTMENT_INTENT_KEYWORDS),
    IntentRule(QaType.DISEASE_SYMPTOM, ("症状", "表现", "征兆", "有哪些不适")),
    IntentRule(QaType.DISEASE_ACOMPANY, ("并发症", "并发", "会引发什么")),
    IntentRule(QaType.DISEASE_CURE_PROB, ("治愈", "治好", "痊愈", "治愈率", "能治好吗")),
    # 治疗周期要抢在治疗方式前： 「治疗需要多久」同时命中「治疗」
    IntentRule(QaType.DISEASE_CURE_LASTTIME, ("多久", "多长时间", "周期", "疗程", "几个月", "几天")),
    IntentRule(QaType.DISEASE_CURE_WAY, ("怎么治", "如何治", "治疗方式", "治疗方法", "怎么处理", "怎么办", "如何改善")),
    IntentRule(QaType.DISEASE_PREVENT, ("预防", "防止", "怎么防", "如何避免")),
    IntentRule(QaType.DISEASE_CAUSE, ("病因", "原因", "为什么", "怎么引起", "怎么会得", "怎么得")),
    IntentRule(QaType.DISEASE_EASY_GET, ("易感", "哪些人", "什么人", "高发", "好发", "人群")),
    # 最泛的一条放最后，前面的都没命中才用它
    IntentRule(QaType.DISEASE_DESC, ("是什么", "什么是", "介绍", "概述", "简介")),
)

# 以「食品」为主语：判「推荐」还是「限制」（业务规则 10.1）
FOOD_LIMIT_KEYWORDS: tuple[str, ...] = ("不能吃", "忌", "限制", "避免", "不宜", "禁忌")

# 以「症状」为主语：用户想知道这个症状对应什么病。
# 这批词必须比疾病的「描述」规则优先——「可能是什么病」里也含「是什么」，
# 不抢先判就会答成一堆疾病介绍，答非所问。
SYMPTOM_INTENT_KEYWORDS: tuple[str, ...] = (
    "可能是什么",
    "是什么病",
    "什么病",
    "哪些病",
    "会是什么",
    "什么原因引起",
    "怎么回事",
    "对应什么",
    "提示什么",
)

# 各对象在「没说清意图」时的默认问法（业务规则 10.2）
DEFAULT_INTENT: dict[HealthObject, QaType] = {
    HealthObject.SYMPTOM: QaType.SYMPTOM_TO_DISEASE,
    HealthObject.DISEASE: QaType.DISEASE_DESC,
    HealthObject.DRUG: QaType.DRUG_TO_DISEASE,
    HealthObject.CHECK: QaType.CHECK_TO_DISEASE,
    HealthObject.FOOD: QaType.FOOD_RECOMMEND_DISEASE,
    HealthObject.DEPARTMENT: QaType.DEPARTMENT_TO_DISEASE,
}


def detect_disease_intent(text: str) -> QaType | None:
    """在疾病视角下判断用户想要什么。判不出来返回 None，由调用方套默认值。"""
    for rule in DISEASE_INTENT_RULES:
        if rule.matches(text):
            return rule.qa_type
    return None
