"""领域服务：判断这次能不能用图谱回答。

图谱不是万能的。它有 3.6 万个节点、10 类关系，但没有「不良反应」「孕期饮食」
这类关系。如果只要问题里出现一个实体就去查图，很容易把「吃阿司匹林有什么
不良反应」答成一串「阿司匹林能治的病」——形式上命中，语义上完全跑偏。

这份策略把「不该查图」的几种情况集中起来，返回一句人类可读的跳过原因，
写进 trace。判断都只依赖问题文本和理解结果，不碰数据库，便于单测。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.service.intent_rules import (
    detect_disease_intent,
    population_terms,
)
from app.contexts.consultation.domain.service.multi_step import looks_like_two_step

# 问药品的不良反应/禁忌。图谱里没有「药品—不良反应」关系，
# 硬走 DRUG_TO_DISEASE 会把「能治哪些病」当成「有哪些副作用」。
ADVERSE_REACTION_KEYWORDS: tuple[str, ...] = (
    "副作用",
    "不良反应",
    "毒副作用",
    "不良作用",
    "用药禁忌",
)

# 症状被问到这些意图时，图谱的「症状→疾病」关系答不了：
# 用户要的是治疗/用药/饮食/检查/预防，不是一份病名清单。
SYMPTOM_INCOMPATIBLE_INTENTS: frozenset[QaType] = frozenset(
    {
        QaType.DISEASE_CAUSE,
        QaType.DISEASE_PREVENT,
        QaType.DISEASE_CURE_LASTTIME,
        QaType.DISEASE_CURE_WAY,
        QaType.DISEASE_CURE_PROB,
        QaType.DISEASE_EASY_GET,
        QaType.DISEASE_DRUG,
        QaType.DISEASE_DO_EAT,
        QaType.DISEASE_NO_EAT,
        QaType.DISEASE_CHECK,
        QaType.DISEASE_DEPARTMENT,
        QaType.DISEASE_ACOMPANY,
    }
)


def graph_query_skip_reason(
    text: str,
    interpretation: Interpretation | None,
) -> str:
    """空串 = 可以查图；非空 = 跳过原因。"""
    text = (text or "").strip()
    if not text:
        return ""

    if interpretation is not None and interpretation.qa_type is QaType.DRUG_TO_DISEASE:
        if any(word in text for word in ADVERSE_REACTION_KEYWORDS):
            return "问题在问药品不良反应，图谱没有对应关系，交由文献召回"

    # 人群限定（孕妇/儿童/老人…）在图谱里没有建模。此时若主语是食物/药品/检查，
    # 「哪些疾病忌吃这个」并不是用户问的「这个人群能不能吃」，宁可交给文献。
    populations = population_terms(text)
    if populations:
        if interpretation is None:
            # 连主语都没理解出来，更不可能判断人群与实体的关系，保守跳过图谱
            return "问题带人群限定，但图谱没有人群维度，交由文献召回"
        if interpretation.subject_object not in {HealthObject.DISEASE, HealthObject.SYMPTOM}:
            return "问题带人群限定，但图谱没有人群维度，交由文献召回"

    # 症状 + 治疗/用药/饮食类意图：图谱只能给出「可能相关的疾病」，答非所问
    if interpretation is not None and interpretation.qa_type is QaType.SYMPTOM_TO_DISEASE:
        intent = detect_disease_intent(text)
        if intent in SYMPTOM_INCOMPATIBLE_INTENTS:
            # 例外：显式两步问法（「先…再…不能吃什么」）。这类句子的第一步就是
            # 症状→疾病，句末的第二步饮食词不该反过来把第一步的图谱查询整个跳过，
            # 否则多步编排拿不到疾病，链路形同虚设（TC-036）。放行后由 _follow_up
            # 用第一步结果继续查该病饮食。
            if looks_like_two_step(text):
                return ""
            return f"症状问题实际在问「{intent.value}」，图谱的关系答不了，交由文献召回"

    return ""
