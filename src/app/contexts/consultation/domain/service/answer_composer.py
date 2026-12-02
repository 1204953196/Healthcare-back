"""领域服务：把知识事实组织成咨询人员能直接读的回答。

为什么不把模板写在适配器里？因为「怎么说话」是业务规则，不是数据访问。
换掉 Neo4j 换成任何别的图库，这段话一个字都不用改。

同时这里也是可靠性判定的落点（FR-023）：
    没有依据        → insufficient，明确说「没找到」
    依据有但没理解透 → partial，提示「按最可能的意思作答」
    依据充分        → supported
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contexts.consultation.domain.model.answer import Reliability
from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType

# 一条回答最多列这么多条，避免刷屏（NFR-PERF-03）
MAX_LISTED_ITEMS = 20

# 置信度低于这个值，说明问题是靠默认规则猜的。
#
# 必须严格大于 question_classifier.CONFIDENCE_DEFAULT（0.8）：分类器只产出
# 1.0（听清了意图）和 0.8（套默认问法）两档，这里若取 0.8，判断就是
# 「0.8 < 0.8」恒假，那句「已按最可能的意思作答」永远出不来——曾经就是 0.8。
CONFIDENCE_FLOOR = 0.9

# 列表型回答：(前缀模板, 是否追加健康边界提示)
LIST_TEMPLATES: dict[QaType, tuple[str, bool]] = {
    QaType.DISEASE_SYMPTOM: ("「{name}」可能出现的症状包括：{items}。", False),
    QaType.SYMPTOM_TO_DISEASE: ("出现「{name}」时，可能相关的疾病有：{items}。", False),
    QaType.DISEASE_DRUG: ("「{name}」在知识库范围内的常用药品包括：{items}。", True),
    QaType.DRUG_TO_DISEASE: ("「{name}」主要用于以下情况：{items}。", True),
    QaType.DRUG_TO_PRODUCER: ("「{name}」目前收录的生产厂商有：{items}。", False),
    QaType.DISEASE_DO_EAT: ("「{name}」适合吃的食物有：{items}。", False),
    QaType.DISEASE_NO_EAT: ("「{name}」应避免的食物有：{items}。", False),
    QaType.FOOD_RECOMMEND_DISEASE: ("「{name}」常用于这些情况的饮食调理：{items}。", False),
    QaType.FOOD_LIMIT_DISEASE: ("「{name}」在下列情况下不建议食用：{items}。", False),
    QaType.DISEASE_CHECK: ("「{name}」通常涉及的检查项目：{items}。", False),
    QaType.CHECK_TO_DISEASE: ("做「{name}」这类检查时，通常与下列情况相关：{items}。", False),
    QaType.DISEASE_DEPARTMENT: ("「{name}」一般就诊于：{items}。", False),
    QaType.DEPARTMENT_TO_DISEASE: ("「{name}」常见接诊的疾病包括：{items}。", False),
    QaType.DISEASE_ACOMPANY: ("「{name}」可能伴随的并发症：{items}。", False),
}

# 文本型回答：字段名 → 中文标签
TEXT_LABELS: dict[QaType, str] = {
    QaType.DISEASE_DESC: "基本描述",
    QaType.DISEASE_CAUSE: "常见病因",
    QaType.DISEASE_PREVENT: "预防建议",
    QaType.DISEASE_CURE_LASTTIME: "参考治疗周期",
    QaType.DISEASE_CURE_WAY: "常见治疗方式",
    QaType.DISEASE_CURE_PROB: "治愈相关情况",
    QaType.DISEASE_EASY_GET: "易感人群",
}

BOUNDARY_HINT = "（以上为健康信息参考，不构成诊断或用药建议，具体请遵医嘱。）"

# 涉及用药、治疗、治愈率的回答必须带边界提示（业务规则 10.4）
BOUNDARY_TYPES: frozenset[QaType] = frozenset(
    {
        QaType.DISEASE_DRUG,
        QaType.DRUG_TO_DISEASE,
        QaType.DISEASE_CURE_WAY,
        QaType.DISEASE_CURE_PROB,
        QaType.DISEASE_CURE_LASTTIME,
    }
)

INSUFFICIENT_TEXT = "知识库中暂时没有找到与这个问题直接对应的资料，建议补充更具体的名称（例如具体的疾病名、症状名）后再试。"

# 文献回答用：每段摘录最多显示多少字，太长就不像回答了
LITERATURE_SNIPPET_LIMIT = 120

LITERATURE_NOTICE = "以下内容摘自医学文献，尚未经人工核验，请结合实际情况判断。"

# 图谱 + 文献混合作答（FR-022）。
# 两块内容必须分开摆，不能让读者以为文献摘录也是查证过的事实。
MIXED_LITERATURE_HEADER = "以下文献内容可作为补充参考（未经人工核验）："

MIXED_NOTICE = "知识图谱只覆盖了问题的一部分，其余内容摘自文献，请核对后再使用。"


@dataclass(frozen=True)
class ComposedAnswer:
    content: str
    reliability: Reliability
    notice: str = ""


class AnswerComposer:
    def compose(self, interpretation: Interpretation, evidence: EvidenceBundle) -> ComposedAnswer:
        if not evidence:
            return ComposedAnswer(
                content=INSUFFICIENT_TEXT,
                reliability=Reliability.INSUFFICIENT,
                notice="依据不足，未能给出回答，请核实问题或补充信息。",
            )

        if interpretation.qa_type in LIST_TEMPLATES:
            content = self._compose_list(interpretation, evidence)
        elif interpretation.qa_type in TEXT_LABELS:
            content = self._compose_text(interpretation, evidence)
        else:
            # 兜底：把依据原样列出来，至少让人看得懂
            content = self._compose_plain(evidence)

        notice = ""
        reliability = Reliability.SUPPORTED
        if interpretation.confidence < CONFIDENCE_FLOOR:
            reliability = Reliability.PARTIAL
            notice = "问题表述不够明确，已按最可能的意思作答，请确认是否符合用户本意。"

        return ComposedAnswer(content=content, reliability=reliability, notice=notice)

    # ------------------------------------------------------------ 文献型回答
    def compose_from_literature(self, question: str, evidence: EvidenceBundle) -> ComposedAnswer:
        """只靠文献作答：把摘录按序排出来，标清出处。

        为什么不直接让模型自由发挥？因为现在没有接大模型，
        摘录式回答至少「每句话都能翻到原文」，比编一段通顺的假话强。
        """
        if not evidence:
            return ComposedAnswer(
                content=INSUFFICIENT_TEXT,
                reliability=Reliability.INSUFFICIENT,
                notice="依据不足，未能给出回答，请核实问题或补充信息。",
            )

        lines = ["以下是文献中与这个问题相关的内容，供参考："]
        for index, item in enumerate(evidence.items, start=1):
            snippet = self._shorten(item.summary)
            lines.append(f"{index}. {snippet}——《{item.title}》")

        lines.append(BOUNDARY_HINT)
        return ComposedAnswer(
            content="\n".join(lines),
            reliability=Reliability.PARTIAL,  # 摘录不等于结论，标成「部分支撑」
            notice=LITERATURE_NOTICE,
        )

    # ------------------------------------------------------------ 混合作答
    def compose_mixed(
        self,
        interpretation: Interpretation,
        structured: EvidenceBundle,
        literature: EvidenceBundle,
    ) -> ComposedAnswer:
        """图谱答一半、文献补另一半（FR-022）。

        为什么不把两块揉成一段话？因为它们的可信度不一样：前半段能翻到知识库条目，
        后半段只是文献原文。揉在一起，读者会默认整段都被确认过，那正是 FR-023
        要防的事。所以结构上硬分开，可靠性标成 partial。
        """
        if not structured:
            # 没有结构化部分就没什么可「混合」了，退化成纯文献回答
            return self.compose_from_literature(interpretation.subject_name, literature)

        # 结构化部分可能已经在结尾带了边界提示，先摘掉，最后统一加一次
        body = self.compose(interpretation, structured).content
        if body.endswith(BOUNDARY_HINT):
            body = body[: -len(BOUNDARY_HINT)].rstrip()

        lines = [body, "", MIXED_LITERATURE_HEADER]
        for index, item in enumerate(literature.items, start=1):
            lines.append(f"{index}. {self._shorten(item.summary)}——《{item.title}》")

        return ComposedAnswer(
            content="\n".join(lines) + "\n" + BOUNDARY_HINT,
            reliability=Reliability.PARTIAL,
            notice=MIXED_NOTICE,
        )

    @staticmethod
    def _shorten(text: str) -> str:
        snippet = (text or "").strip().replace("\n", " ")
        if len(snippet) <= LITERATURE_SNIPPET_LIMIT:
            return snippet
        return snippet[:LITERATURE_SNIPPET_LIMIT] + "…"

    # ------------------------------------------------------------ 边界提示
    @staticmethod
    def ensure_boundary(content: str) -> str:
        """无条件补健康边界提示。文献类内容一律要带，不管问的是哪一类。"""
        if BOUNDARY_HINT in content:
            return content
        return content + BOUNDARY_HINT

    @staticmethod
    def with_boundary(content: str, qa_type: QaType) -> str:
        """给模型生成的回答补上健康边界提示。

        模板回答里已经写死了提示，但模型输出是自由的，
        所以这里统一兜一道——不能因为换了生成方式就丢掉合规要求。
        """
        if qa_type in BOUNDARY_TYPES:
            return AnswerComposer.ensure_boundary(content)
        return content

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _compose_list(interpretation: Interpretation, evidence: EvidenceBundle) -> str:
        template, needs_boundary = LIST_TEMPLATES[interpretation.qa_type]

        names = [item.title for item in evidence.items]
        shown = names[:MAX_LISTED_ITEMS]
        # 用知识库里的真实总数，而不是「查回来几条」——皮肤科挂着六百多个疾病，
        # 拿截断后的条数去算，回答里那句「另有 N 项」会差得很离谱
        hidden = max(0, evidence.known_total - len(shown))

        content = template.format(name=interpretation.subject_name, items="、".join(shown))
        if hidden:
            content += f"（另有 {hidden} 项未列出）"
        if needs_boundary:
            content += BOUNDARY_HINT
        return content

    @staticmethod
    def _compose_text(interpretation: Interpretation, evidence: EvidenceBundle) -> str:
        label = TEXT_LABELS[interpretation.qa_type]
        body = evidence.items[0].summary.strip()
        return f"「{interpretation.subject_name}」的{label}：{body}"

    @staticmethod
    def _compose_plain(evidence: EvidenceBundle) -> str:
        lines = [item.to_display() for item in evidence.items]
        return "从知识库中查到以下信息：" + "；".join(lines) + "。"
