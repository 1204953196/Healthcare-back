"""多步问题编排：用上一步的查询结果驱动下一步（TC-031 / FR-025）。

当前 RAG 管道是「一次改写 + 两路并行召回」，遇到「先判断我描述的可能是哪种病，
再给出该病的饮食建议」这类问题，第二步只会被当成泛化的检索词，答不出
「第一步得到的那个病」的饮食。

这里补的是一段**有界的两步规划**，不引入自由 Agent 循环：

    第一步  症状 → 疾病（管道已有的精确图谱查询）
    第二步  取第一步的首个疾病 → 查它的饮食关系（宜吃 / 忌吃）

只认「再 / 然后 / 接着」这类显式第二步标记 + 饮食诉求，且只在第一步确实
产出了疾病时触发。判不出来就返回 None，管道保持原行为——宁可少一个能力，
也不要把单步问题错误拆成两步。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType

# 显式的第二步标记。中文里「再」「然后」「接着」是顺序关系最直接的信号
SECOND_STEP_HINTS: tuple[str, ...] = (
    "再",
    "然后",
    "接着",
    "随后",
    "并给出",
    "并说明",
    "并结合",
)

# 第二步想要的信息类型
DIET_HINTS: tuple[str, ...] = ("饮食", "吃什么", "吃哪些", "忌口", "食物", "食谱", "营养")
LIMIT_HINTS: tuple[str, ...] = ("忌口", "不能吃", "不宜吃", "避免吃", "限制", "禁忌")

# 第二步最多带几条依据，避免把整张饮食表塞进回答
MAX_FOLLOW_UP_ITEMS = 10


def looks_like_two_step(text: str) -> bool:
    """这句话是不是「显式两步」问法：带第二步标记 + 饮食诉求。

    和 `plan_follow_up` 的前置判定用同一组标记，二者必须口径一致：
    图谱查询策略（graph_query_policy）靠它决定「症状问句里出现了『不能吃』、
    要不要跳过第一步的症状→疾病查询」。两步问法的第一步正是症状→疾病，
    不能因为句子里带了第二步的饮食词就整条跳过图谱（否则第二步永远拿不到
    第一步的疾病，多步链路形同虚设——TC-036 实测缺口）。
    """
    content = (text or "").strip()
    if not content:
        return False
    return any(hint in content for hint in SECOND_STEP_HINTS) and any(
        hint in content for hint in DIET_HINTS
    )


@dataclass(frozen=True)
class FollowUpPlan:
    disease: str
    qa_type: QaType
    subject: str  # 第一步的主语（症状名），仅用于日志与展示
    relation_label: str

    def describe(self) -> str:
        return f"{self.subject} → {self.disease} → {self.relation_label}"


def plan_follow_up(
    text: str,
    interpretation: Interpretation | None,
    first_step_items: list,
    ranker: Callable[[list[str], QaType], list[str]] | None = None,
) -> FollowUpPlan | None:
    """判断这个问题是否需要「以上一步结果为输入」的第二步查询。

    first_step_items 是第一步精确查询返回的依据（title 即疾病名）。

    ranker 是可选的候选排序器（知识源的 rank_diseases 能力）：
    给它候选疾病名和第二步要查的类型，它把候选排好序。
    不给就沿用旧行为——取候选里的第一个。
    """
    if interpretation is None or interpretation.qa_type is not QaType.SYMPTOM_TO_DISEASE:
        return None

    content = (text or "").strip()
    if not content or not looks_like_two_step(content):
        return None

    diseases = [item.title for item in first_step_items if getattr(item, "title", "")]
    if not diseases:
        return None

    qa_type = (
        QaType.DISEASE_NO_EAT
        if any(hint in content for hint in LIMIT_HINTS)
        else QaType.DISEASE_DO_EAT
    )
    return FollowUpPlan(
        disease=_pick_disease(diseases, qa_type, ranker),
        qa_type=qa_type,
        subject=interpretation.subject_name,
        relation_label="忌吃" if qa_type is QaType.DISEASE_NO_EAT else "宜吃",
    )


def _pick_disease(
    diseases: list[str],
    qa_type: QaType,
    ranker: Callable[[list[str], QaType], list[str]] | None,
) -> str:
    """挑第二步要查的疾病。

    默认取候选里的第一个——也就是名字排在最前的那个。问题是这个顺序是
    为了翻页稳定才按名字排的，字母序最前常常是罕见病：Reiter 综合征、
    Turcot 综合征排在「口腔溃疡」「头晕」的候选最前，而它们的饮食关系是 0 条，
    第二步查出来是空的，整条多步链路白跑（OBS-6）。

    给了 ranker 就按它排好的顺序取第一个；排序失败或排不出候选内的名字，
    都退回原来的第一个，不让排序把整条链路带崩。
    """
    if not callable(ranker):
        return diseases[0]
    try:
        ranked = list(ranker(diseases, qa_type) or [])
    except Exception:
        return diseases[0]
    allowed = set(diseases)
    for name in ranked:
        if name in allowed:
            return name
    return diseases[0]


def follow_up_interpretation(plan: FollowUpPlan) -> Interpretation:
    """把第二步计划变成一次普通的图谱查询意图。"""
    return Interpretation(
        subject_object=HealthObject.DISEASE,
        subject_name=plan.disease,
        qa_type=plan.qa_type,
        confidence=1.0,
    )
