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

# 询问「能不能吃」时用的许可词。「能不能吃」「可以吃吗」「能吃水果吗」这类说法
# 中间往往夹着具体食物，光靠枚举关键词会漏（「能吃」后面跟「水果吗」就匹配不上
# 「能吃吗」），所以再配合疑问语气判断，见 asks_eat_permission。
EAT_PERMISSION_HINTS: tuple[str, ...] = (
    "能不能吃",
    "可不可以吃",
    "能否吃",
    "能不能食用",
    "能吃",
    "可以吃",
    "适合吃",
    "宜吃",
)

# 这些是「禁忌」的陈述或问法，不是「允许性」疑问，不能被 asks_eat_permission 抢走
EAT_LIMIT_HINTS: tuple[str, ...] = ("不能吃", "不可以吃", "不宜吃", "不适合吃", "避免吃", "忌吃")

# 疑问语气收尾。中文问句的标点常被省略，所以标点先剥掉再判断
QUESTION_TAILS: tuple[str, ...] = ("吗", "么", "呢")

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

# 以「药品」为主语：用户想知道这个药有哪些厂家 / 牌子。
# 图谱里补上「药品→厂商」归属关系后，这类问法才落地成答案；
# 在此之前查不到数据，会如实回退到「依据不足」，而不是硬答成「治什么病」。
PRODUCER_INTENT_KEYWORDS: tuple[str, ...] = (
    "牌子",
    "品牌",
    "厂家",
    "厂商",
    "生产商",
    "生产企业",
    "生产厂家",
    "哪家生产",
    "哪家厂",
    "谁生产",
    "哪个厂",
    "哪些厂",
    "什么厂",
    "哪个厂家",
    "哪些厂家",
    "什么厂家",
)

# 建议类诉求：用户要的是「怎么办」，而不是「查某个字段」（FR-021）。
# 图谱里没有「改善办法」「注意事项」这类字段，硬套 10.2 的默认问法一定答偏：
# 「失眠有什么办法改善」会被答成「失眠可能相关的疾病」。
# 注意不要收裸「注意」——「注意力不集中」是一个症状名，会被误伤。
ADVICE_KEYWORDS: tuple[str, ...] = (
    "改善",
    "缓解",
    "调理",
    "调养",
    "护理",
    "保养",
    "怎么办",
    "怎么处理",
    "办法",
    "注意事项",
    "注意什么",
    "该注意",
    "要注意",
    "平时注意",
    "日常注意",
    "生活上注意",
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
    # 「能不能吃」必须先判：它和「能吃什么」只差一个字，但前者要禁忌清单、
    # 后者要推荐清单。放进规则表里做不到——许可词后面常常还跟着食物名。
    if asks_eat_permission(text):
        return QaType.DISEASE_NO_EAT

    for rule in DISEASE_INTENT_RULES:
        if rule.matches(text):
            return rule.qa_type
    return None


def asks_eat_permission(text: str) -> bool:
    """是不是在问「能不能吃 / 可以吃吗」这类许可性问题。

    判定只看两件事：句子里有许可词，且整句是疑问语气。
    为什么不直接往关键词表里加「能吃吗」：用户实际会说「能吃水果吗」
    「可以吃鸡蛋么」，食物名夹在中间，枚举关键词一定会漏。

    为什么许可性问题归到「忌吃」而不是「宜吃」：用户真正想确认的是
    「这个东西我是不是该避开」，禁忌清单能直接回答；推荐清单答不了这个。
    """
    cleaned = (text or "").strip().rstrip("？?。.!！")
    if not cleaned:
        return False
    if any(word in cleaned for word in EAT_LIMIT_HINTS):
        # 「不能吃吗」「忌口吗」已经是禁忌问法，走常规规则即可
        return False
    if not any(hint in cleaned for hint in EAT_PERMISSION_HINTS):
        return False
    return cleaned.endswith(QUESTION_TAILS) or any(
        word in cleaned for word in ("能不能", "可不可以", "能否")
    )


def asks_for_producer(text: str) -> bool:
    """是不是在问「这个药有哪些厂家 / 牌子」。

    只看有没有厂商侧的词，不要求疑问语气——「有哪些牌子」「什么厂家」「生产厂家」
    陈述式也能命中。判定范围由调用方按本轮 / 整句分别传入。
    """
    return any(word in (text or "") for word in PRODUCER_INTENT_KEYWORDS)
