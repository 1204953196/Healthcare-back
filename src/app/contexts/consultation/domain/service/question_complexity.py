"""领域服务：判断一个问题该查哪些资料（FR-024 / FR-022）。

这个判断必须保守。需求 FR-024 说得很直接：「对于简单问题，不应强制进行不必要的查询」。
向量检索要跑一次编码、一次近邻搜索，比查图谱贵得多，能省就要省。

所以这里不按「句子长短」猜，而是看**问题的追问点是不是超出了图谱的字段范围**：
    图谱答得了   症状、病因、预防、治疗周期、治疗方式、治愈、易感、描述、
                并发症、宜吃、忌吃、药品、检查、科室
    图谱答不了   副作用、注意事项、护理、区别、传染性、原理…

前半句能图谱回答，后半句只能文献补充——这种才是需求说的「复杂问题」。
两半都有，就两边都查、合起来答（FR-022 多来源信息辅助回答）。
"""

from __future__ import annotations

from enum import Enum

from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType


class Complexity(str, Enum):
    """问题的资料需求等级。"""

    SIMPLE = "简单"  # 图谱足够，不查文献
    COMPLEX = "复杂"  # 图谱能答一部分，另有内容只能靠文献
    OPEN = "开放"  # 认不出实体，只能靠文献


# 这批词都指向「图谱里没有对应字段」的内容。
# 加词之前先确认它在 intent_rules 的关键词表里确实不存在——
# 否则一个简单的「感冒的病因」也会被当成复杂问题，白查一次向量库。
EXPLANATORY_KEYWORDS: tuple[str, ...] = (
    # 用药安全
    "副作用",
    "不良反应",
    "有危害",
    "危害",
    "严重吗",
    "危险吗",
    # 日常照护
    "注意事项",
    "注意什么",
    "要注意",
    "怎么护理",
    "护理",
    "调理",
    "生活上",
    "日常",
    # 比较与鉴别
    "区别",
    "有什么不同",
    "对比",
    "哪个好",
    "哪种好",
    "怎么区分",
    # 传染与遗传
    "传染",
    "遗传",
    # 机制与影响
    "原理",
    "机制",
    "会有什么影响",
    "有什么影响",
    "后果",
)


class ComplexityJudge:
    """判断一条问题需要哪些资料。纯规则，可解释、可测试。"""

    def judge(self, interpretation: Interpretation, text: str) -> Complexity:
        if not interpretation.is_actionable:
            # 没认出实体，图谱无从下手，只能交给文献
            return Complexity.OPEN

        # 处理建议是「图谱答一半、文献补一半」：可能疾病与就诊科室在图谱里，
        # 护理/缓解建议只在文献里。所以固定按复杂问题处理，不能因为
        # 问题里没有「护理」这类词就跳过检索——「怎么办」本身就在问这个。
        if interpretation.qa_type is QaType.SYMPTOM_ADVICE:
            return Complexity.COMPLEX

        # 一句话问了两件事：只要其中一件在问答类型表里，另一件就一定有落空的风险，
        # 不能因为「没有副作用这类词」就判简单——那会把文献补充这条路也关掉。
        if interpretation.is_compound:
            return Complexity.COMPLEX

        if any(word in text for word in EXPLANATORY_KEYWORDS):
            return Complexity.COMPLEX

        return Complexity.SIMPLE
