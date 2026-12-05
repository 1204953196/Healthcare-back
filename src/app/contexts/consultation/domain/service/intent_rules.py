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

import re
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
#
# 注意：这里只放「许可/能力」词（能不能 / 可以 / 能 / 能否），不放「适合吃 / 宜吃」。
# 后者是明确的推荐诉求（见 DISEASE_DO_EAT 规则），若混进许可词就会让
# 「感冒适合吃什么」被误判成忌口查询（业务规则 10.1.2 要求它走推荐一侧）。
EAT_PERMISSION_HINTS: tuple[str, ...] = (
    "能不能吃",
    "可不可以吃",
    "能否吃",
    "能不能食用",
    "能吃",
    "可以吃",
)

# 这些是「禁忌」的陈述或问法，不是「允许性」疑问，不能被 asks_eat_permission 抢走
EAT_LIMIT_HINTS: tuple[str, ...] = ("不能吃", "不可以吃", "不宜吃", "不适合吃", "避免吃", "忌吃")

# 疑问语气助词。注意「什么」结尾的「么」是疑问代词、不是语气助词——
# 「能吃什么」问的是可选范围（推荐），不是许可性疑问，不能被当成「…吗」。
YES_NO_PARTICLES: tuple[str, ...] = ("吗", "呢")
WH_QUESTION_TAIL = "什么"


def _ends_with_yes_no_particle(text: str) -> bool:
    """句尾是不是「…吗 / …呢」这类是非问，或「能吃么」这种把「么」当「吗」用的说法。

    排除「什么」：「吃点什么 / 能吃什么 / 吃什么」是在问可选范围，属推荐侧，
    不能因为末尾带「么」就被许可判定抢走。
    """
    if not text:
        return False
    if text.endswith(WH_QUESTION_TAIL):
        return False
    return text.endswith(YES_NO_PARTICLES) or text.endswith("么")

# 人群限定词。同一人群的多种说法展开成一组，检索与依据准入都按这组同义词判断。
# 「孕妇」和「高血压」不是同义词，任何情况下都不能互相替代——这是人群类问题
# 被挂到高血压论文上的直接原因，所以人群要作为独立维度参与匹配，而不是被丢掉。
POPULATION_ALIASES: dict[str, tuple[str, ...]] = {
    "孕妇": ("孕妇", "孕期", "妊娠期", "妊娠", "怀孕", "准妈妈", "孕妈"),
    "哺乳期": ("哺乳期", "哺乳", "产妇", "产后"),
    "婴幼儿": ("婴幼儿", "婴儿", "宝宝", "新生儿"),
    "儿童": ("儿童", "小孩", "孩子", "幼儿", "小儿"),
    "老年人": ("老年人", "老人", "老年"),
}

# 「能吃杏仁吗」里的杏仁夹在许可词和疑问词中间，枚举食物名永远列不全。
# 只抽句尾「许可词 + 名词性片段」，用来判断本轮是否自带对象。
_EAT_OBJECT = re.compile(
    r"(?:能不能吃|可不可以吃|能不能食用|能否吃|可以吃|能吃|食用|吃)"
    r"(?!吗|么|呢|吧)([\u4e00-\u9fa5]{1,12}?)"
    r"(?:吗|么|呢|吧)?[？?。!！]?\s*$"
)


def population_terms(text: str) -> tuple[str, ...]:
    """本轮出现的人群词 → 展开后的同义词组（去重）。"""
    found: list[str] = []
    for aliases in POPULATION_ALIASES.values():
        # 命中任一说法就把这一人群的全部说法都带进来：用户说「孕妈」，
        # 文献里写的是「妊娠期」，两边也要能对上。
        if any(alias in (text or "") for alias in aliases):
            found.extend(aliases)
    return tuple(dict.fromkeys(found))


def eat_object(text: str) -> str | None:
    """抽出「能吃 X 吗」里的 X。只认句尾结构，避免把「吃了吗」误判成自带对象。"""
    matched = _EAT_OBJECT.search((text or "").strip())
    return matched.group(1) if matched else None


def is_population_self_contained(text: str) -> bool:
    """人群限定 + 本轮自带对象 = 完整的新主题，不该再借上一轮的疾病。

    「那孕妇能吃吗」只给了人群、没给对象，仍是追问，沿袭上一轮；
    「孕妇能吃杏仁吗」两样都点明了，再拼上一轮的高血压就会把人群和疾病错误绑定。
    """
    return bool(population_terms(text)) and bool(eat_object(text))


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

# 以「药品」为主语：用户想知道这个药治什么病（适应症 / 主治）。
# 和厂商词一样，只认「明确在问疗效」的说法，不把「有什么副作用」算进来。
INDICATION_INTENT_KEYWORDS: tuple[str, ...] = (
    "治什么病",
    "治哪些病",
    "治疗什么",
    "治疗哪些",
    "主治",
    "适应症",
    "适应证",
    "用来治",
    "用于治疗",
    "能治",
    "治啥",
    "管什么",
    "有什么功效",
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

# 「这个症状该治/怎么治」也是最常见的建议类问法。它们同时是疾病的意图词
# （见 DISEASE_INTENT_RULES 里的「治疗方式」），所以在症状主语下单独收一份：
# 疾病问「怎么治」有 cure_way 字段可查，症状没有，只能走处理建议。
TREATMENT_ADVICE_KEYWORDS: tuple[str, ...] = (
    "怎么治",
    "如何治",
    "怎么治疗",
    "如何治疗",
    "治疗方法",
    "治疗方式",
    "怎么改善",
    "如何改善",
    "怎么缓解",
    "如何缓解",
    "怎么护理",
    "如何处理",
)

# 症状 + 这些诉求时，图谱的「症状→疾病」答不了（用户要的是处理建议，
# 不是一串病名），也不能只丢给文献——文献没有对应语料时就会答「查不到」。
# 这类问题走 SYMPTOM_ADVICE：可能相关的疾病 + 建议就诊科室。
SYMPTOM_ADVICE_KEYWORDS: tuple[str, ...] = ADVICE_KEYWORDS + TREATMENT_ADVICE_KEYWORDS


# 各对象在「没说清意图」时的默认问法（业务规则 10.2）
DEFAULT_INTENT: dict[HealthObject, QaType] = {
    HealthObject.SYMPTOM: QaType.SYMPTOM_TO_DISEASE,
    HealthObject.DISEASE: QaType.DISEASE_DESC,
    HealthObject.DRUG: QaType.DRUG_TO_DISEASE,
    HealthObject.CHECK: QaType.CHECK_TO_DISEASE,
    HealthObject.FOOD: QaType.FOOD_RECOMMEND_DISEASE,
    HealthObject.DEPARTMENT: QaType.DEPARTMENT_TO_DISEASE,
    # 后台新注册的实体类型暂无固定问答：交给开放式检索（TC-074）
    HealthObject.OTHER: QaType.OPEN_QUESTION,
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


# 「宜吃」与「忌吃」同时出现时的并列意图判定。
# 关键是要和裸「吃什么」区分开：「感冒不能吃什么」里的「吃什么」并不是在问推荐，
# 只是「不能吃＋什么」的组合，不能因此多查一路宜吃。所以推荐侧只认带明确推荐倾向
# 的说法（适合/宜/推荐/…好），忌口侧只认明确的禁忌说法。
_FOOD_RECOMMEND_ONLY: tuple[str, ...] = ("吃什么好", "适合吃", "推荐吃", "宜吃", "吃点什么")
_FOOD_LIMIT_ONLY: tuple[str, ...] = ("不能吃", "不可以吃", "不适合吃", "不宜吃", "忌吃", "忌口", "避免吃")


def detect_disease_food_secondary(qa_type: QaType | None, text: str) -> QaType | None:
    """疾病饮食问法里是否还顺带问了另一侧（宜吃 ⇄ 忌吃）。

    业务规则 10.1 要求推荐与限制不能混淆；当一句话同时点名两侧
    （「感冒适合吃什么、又有哪些不能吃」），就把没被选为主问法的另一侧
    记进 secondary，交给并列问句链路各查一次。单侧问法返回 None，行为不变。
    """
    if not text:
        return None
    if qa_type is QaType.DISEASE_NO_EAT and any(w in text for w in _FOOD_RECOMMEND_ONLY):
        return QaType.DISEASE_DO_EAT
    if qa_type is QaType.DISEASE_DO_EAT and any(w in text for w in _FOOD_LIMIT_ONLY):
        return QaType.DISEASE_NO_EAT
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
    return _ends_with_yes_no_particle(cleaned) or any(
        word in cleaned for word in ("能不能", "可不可以", "能否")
    )


def asks_for_producer(text: str) -> bool:
    """是不是在问「这个药有哪些厂家 / 牌子」。

    只看有没有厂商侧的词，不要求疑问语气——「有哪些牌子」「什么厂家」「生产厂家」
    陈述式也能命中。判定范围由调用方按本轮 / 整句分别传入。
    """
    return any(word in (text or "") for word in PRODUCER_INTENT_KEYWORDS)


def asks_for_indication(text: str) -> bool:
    """是不是在问「这个药能治什么病」——与厂商词对称的一侧。

    单独出现时仍走默认的「药品—疾病」问法；只有和厂商词同时出现，
    调用方才会把这句话拆成两个问题分别作答。
    """
    return any(word in (text or "") for word in INDICATION_INTENT_KEYWORDS)


def first_keyword_index(text: str, keywords: tuple[str, ...]) -> int:
    """这句话里最早出现的关键词位置，没出现返回 -1。

    并列问句要按「谁先说」决定主问题：先说「治什么病」就先用疾病作答，
    先说「哪些厂商」就先答厂商。只判有没有不够用。
    """
    positions = [text.find(word) for word in keywords if text and word in text]
    return min(positions) if positions else -1


def asks_symptom_advice(text: str) -> bool:
    """症状主语下是不是在问「那该怎么办」。

    和疾病主语的处理方式不同：疾病有 cure_way / prevent 字段可以承接，
    症状没有任何属性字段，只能组合作答（症状→疾病→科室）。
    因此这里把「怎么办」「怎么治疗」「怎么缓解」统一收进来，
    避免同一个诉求因措辞不同走进两条链路、最后都答「查不到」。
    """
    return any(word in (text or "") for word in SYMPTOM_ADVICE_KEYWORDS)

