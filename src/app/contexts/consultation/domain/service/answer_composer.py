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
from app.contexts.consultation.domain.model.answer_section import AnswerSection
from app.contexts.consultation.domain.model.evidence import EvidenceBundle
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.service import red_flags

# 一条回答最多列这么多条，避免刷屏（NFR-PERF-03）。
# 与 ContextAssembler.DEFAULT_MAX_GRAPH_ITEMS 保持一致：进入上下文的图谱事实
# 就是 30 条，模板列出来的条数与依据清单也就一一对应，不会出现「正文列了 20 条、
# 依据却有 30 条」这种对不上的账。
MAX_LISTED_ITEMS = 30

# 置信度低于这个值，说明问题是靠默认规则猜的。
#
# 必须严格大于 question_classifier.CONFIDENCE_DEFAULT（0.8）：分类器只产出
# 1.0（听清了意图）和 0.8（套默认问法）两档，这里若取 0.8，判断就是
# 「0.8 < 0.8」恒假，那句「已按最可能的意思作答」永远出不来——曾经就是 0.8。
CONFIDENCE_FLOOR = 0.9

# 列表型回答：(前缀模板, 是否追加健康边界提示)
LIST_TEMPLATES: dict[QaType, tuple[str, bool]] = {
    QaType.DISEASE_SYMPTOM: ("「{name}」可能出现的症状包括：{items}。", False),
    QaType.SYMPTOM_TO_DISEASE: ("「{name}」可能和这些疾病有关（只是可能方向，不等于诊断）：{items}。", False),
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

# 症状处理建议（「XX 了怎么办」）。
#
# 只答「该往哪儿走」，不铺疾病清单：用户问这件事的时候要的是下一步动作，
# 不是一张病名表。三十个病名分成四类摆出来，读到第三行就只剩焦虑——
# 这也是产品方明确否掉的那一版。所以正文只留两件事：
#   一级方向（挂什么科）＋ 什么时候必须去（就医时机）。
# 疾病名只作为依据留在「依据清单」里，供追溯和展开，不进正文。
SYMPTOM_ADVICE_INTRO = (
    "关于「{name}」，我没法替你判断具体是什么问题，但可以告诉你该往哪儿走："
)
SYMPTOM_ADVICE_DEPARTMENT_TEMPLATE = "需要看医生的话，挂{items}比较合适（具体以医院分诊为准）。"
SYMPTOM_ADVICE_NO_DEPARTMENT = "拿不准挂哪个科，到医院分诊台问一句就行，别为了选科室耽误时间。"
SYMPTOM_ADVICE_NEXT_STEP = "想再细问「可能是什么问题」，也可以接着问我。"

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
        # 处理建议虽然不是治疗方案，但它会被当成「该怎么办」的依据，
        # 比任何一类固定问答都更需要边界提示。
        QaType.SYMPTOM_ADVICE,
    }
)

INSUFFICIENT_TEXT = "知识库中暂时没有找到与这个问题直接对应的资料，建议补充更具体的名称（例如具体的疾病名、症状名）后再试。"

# 并列问句里某一问查空时的说法。关键是「点名这一问没资料」而不是让整条回答
# 退回 INSUFFICIENT_TEXT：另一问可能已经有答案，整体说「没找到」等于把答出来的也否掉了。
MISSING_SECTION_TEMPLATES: dict[QaType, str] = {
    QaType.DRUG_TO_DISEASE: "「{name}」的适应症（能治什么病）知识库里暂无收录，这一问暂时答不了。",
    QaType.DRUG_TO_PRODUCER: "「{name}」的生产厂商知识库里暂无收录，这一问暂时答不了。",
}
MISSING_SECTION_FALLBACK = "关于「{name}」，「{label}」这一问知识库里暂无收录，暂时答不了。"

# 一句话问了两件事、只答全一件时的提示。可靠性必须降成 partial：
# 答全了的那一问可以信，整条回答不能算「依据充分」。
COMPOUND_NOTICE = "这句话问了两件事，其中一件没有查到依据，已分别说明，请核对后再使用。"
COMPOUND_AMBIGUOUS_NOTICE = "问题表述不够明确，已按最可能的意思作答，请确认是否符合用户本意。"

# 文献回答用：每段摘录最多显示多少字，太长就不像回答了
LITERATURE_SNIPPET_LIMIT = 120

LITERATURE_NOTICE = "以下内容摘自医学文献，尚未经人工核验，请结合实际情况判断。"

# 图谱 + 文献混合作答（FR-022）。
# 两块内容必须分开摆，不能让读者以为文献摘录也是查证过的事实。
MIXED_LITERATURE_HEADER = "以下文献内容可作为补充参考（未经人工核验）："

MIXED_NOTICE = "知识图谱只覆盖了问题的一部分，其余内容摘自文献，请核对后再使用。"


def truncation_hint(total: int, shown: int) -> str:
    """（已停用）列表被截断时的文字提示。

    **正文不再追加任何「另有 N 项」**，这个函数只为还在引用它的老代码保留。
    原因：正文列出来的名字（模型常只挑 8 个）与依据里的条数（上下文 30 条）
    是两个口径，写进正文就会出现「正文列了 8 个、提示说少了 8 项」这种自相矛盾。
    截断状态统一由界面上那条「另有 N 项」横幅表达——它只在确认点得开时才出现。
    """
    hidden = max(0, int(total) - int(shown))
    if hidden <= 0:
        return ""
    return f"（共 {total} 项，另有 {hidden} 项未列出）"


# 饮食类依据的关系标签。图谱适配器输出人类可读标签（宜吃/忌吃），
# 旧数据 / 测试替身可能仍是关系名，两种都认。
_DIET_RELATION_LABELS = frozenset({"do_eat", "no_eat", "recommand_eat", "宜吃", "忌吃", "推荐"})


def _is_diet_fact(item) -> bool:
    return (getattr(item, "summary", "") or "") in _DIET_RELATION_LABELS


# 处理建议里「科室」依据的标记。适配器写关系名 belongs_to，
# 旧数据 / 测试替身可能直接写中文，两种都认。
_DEPARTMENT_RELATION_LABELS = frozenset({"belongs_to", "就诊科室", "科室"})


def _is_department_fact(item) -> bool:
    return (getattr(item, "summary", "") or "") in _DEPARTMENT_RELATION_LABELS


def _has_diet_facts(evidence: EvidenceBundle) -> bool:
    return any(_is_diet_fact(item) for item in evidence.items)


def _dedupe(names) -> list[str]:
    """按出现顺序去重。多个疾病挂同一个科时，科室名会在依据里重复出现。"""
    seen: dict[str, None] = {}
    for name in names:
        if name and name not in seen:
            seen[name] = None
    return list(seen)


def _display_list_item(item) -> str:
    """列表型答案里一条依据的呈现文本。

    默认就是标题。疾病→用药被富化过厂商时，依据带 `note`（如「生产厂商：999…」），
    这里把它拼到药名后面，让正文里能读出厂商；其余问答没有 note，输出与原样一致。
    """
    title = item.title
    note = getattr(item, "note", "")
    return f"{title}（{note}）" if note else title


@dataclass(frozen=True)
class ComposedAnswer:
    content: str
    reliability: Reliability
    notice: str = ""


class AnswerComposer:
    def compose(
        self,
        interpretation: Interpretation,
        evidence: EvidenceBundle,
        *,
        focus: str = "",
    ) -> ComposedAnswer:
        """把依据组织成回答。

        focus 是多步编排第二步实际查过饮食的疾病名（见 multi_step 的取舍）。
        传它进来，「以「X」为例」里的 X 才和第二步查的数据对得上；
        不传就退回「依据里第一个疾病」——那只是位置，不是意图。
        """
        if not evidence:
            return ComposedAnswer(
                content=INSUFFICIENT_TEXT,
                reliability=Reliability.INSUFFICIENT,
                notice="依据不足，未能给出回答，请核实问题或补充信息。",
            )

        if (
            interpretation.qa_type is QaType.SYMPTOM_TO_DISEASE
            and _has_diet_facts(evidence)
        ):
            # 多步问题的回答：先给可能的疾病，再综合第二步查到的饮食信息（TC-031）
            content = self._compose_multi_step(interpretation, evidence, focus)
        elif interpretation.qa_type is QaType.FOOD_RECOMMEND_DISEASE:
            # 食品→疾病同时覆盖推荐与限制两侧，正文必须把两者分开说（TC-020）
            content = self._compose_food_disease(interpretation, evidence)
        elif interpretation.qa_type is QaType.SYMPTOM_ADVICE:
            # 症状的处理建议：疾病清单 + 就诊科室，两段必须分开说
            content = self._compose_symptom_advice(interpretation, evidence)
        elif interpretation.qa_type in LIST_TEMPLATES:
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

    # ------------------------------------------------------------ 并列表作答
    def compose_sections(
        self, interpretation: Interpretation, sections: tuple[AnswerSection, ...]
    ) -> ComposedAnswer:
        """一句话问了几件事，就分几段作答——包括「这一问没有资料」也要说出来。

        为什么不复用 compose() 拼两遍：那样每段都会自带边界提示，拼出来是两句
        「不构成诊断」；而且某一问为空时 compose() 会返回整段「没找到」，
        把另一问已经答出来的内容一起吞掉。

        可靠性只降不升：只要有一问落下，整条回答最高 partial。用户看到的是
        「一问有答案、一问没答案」，标成「依据充分」会让咨询人员拿它当完整结论用。
        """
        if not sections:
            return self.compose(interpretation, EvidenceBundle())

        blocks: list[str] = []
        missing: list[QaType] = []
        for section in sections:
            if section.answered:
                blocks.append(
                    self._list_body(
                        interpretation.subject_name, section.qa_type, section.evidence
                    )
                )
            else:
                missing.append(section.qa_type)
                blocks.append(self._missing_body(interpretation.subject_name, section.qa_type))

        content = "\n\n".join(blocks)
        if any(section.qa_type in BOUNDARY_TYPES for section in sections):
            # 单独一行收尾：挂在最后一段末尾，会读成「厂商清单需要遵医嘱」
            content = f"{content}\n\n{BOUNDARY_HINT}"

        notices: list[str] = []
        reliability = Reliability.SUPPORTED
        if missing:
            reliability = Reliability.PARTIAL
            notices.append(COMPOUND_NOTICE)
        if interpretation.confidence < CONFIDENCE_FLOOR:
            reliability = Reliability.PARTIAL
            notices.append(COMPOUND_AMBIGUOUS_NOTICE)

        return ComposedAnswer(
            content=content,
            reliability=reliability,
            notice=" ".join(notices),
        )

    @staticmethod
    def _missing_body(name: str, qa_type: QaType) -> str:
        template = MISSING_SECTION_TEMPLATES.get(qa_type)
        if template is not None:
            return template.format(name=name)
        return MISSING_SECTION_FALLBACK.format(name=name, label=qa_type.value)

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
        *,
        focus: str = "",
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
        body = self.compose(interpretation, structured, focus=focus).content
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
        content = AnswerComposer._list_body(
            interpretation.subject_name, interpretation.qa_type, evidence
        )
        if needs_boundary:
            content += BOUNDARY_HINT
        return content

    @staticmethod
    def _list_body(name: str, qa_type: QaType, evidence: EvidenceBundle) -> str:
        """列表型回答的正文，不带边界提示——边界由调用方统一加一次。

        并列表作答要拼好几段，每段各加一遍提示就会叠出两句「不构成诊断」。

        **正文不写「另有 N 项未列出」**：正文列的是模型/模板挑出来的名字，
        依据里是上下文里的全部事实，两个条数不是一回事。写进正文就会出现
        「正文列了 8 个、提示说 38 项里少了 8 项」这种对不上的账。
        截断状态一律由界面上的横幅表达，那条横幅只在确认还点得开时才出现。
        """
        entry = LIST_TEMPLATES.get(qa_type)
        if entry is None:
            # 未来新增的并列表问法若还不是列表型，退回「原样陈述」，不留空段
            return AnswerComposer._compose_plain(evidence)

        template = entry[0]
        names = [_display_list_item(item) for item in evidence.items]
        shown = names[:MAX_LISTED_ITEMS]
        return template.format(name=name, items="、".join(shown))

    @staticmethod
    def _compose_food_disease(interpretation: Interpretation, evidence: EvidenceBundle) -> str:
        """食品→疾病：推荐侧与限制侧分开列，不能混成一句「和这些疾病有关」。

        依据的 summary 携带关系标签（宜吃 / 推荐 / 忌吃），据此分组；
        summary 仍是旧值（do_eat / recommand_eat / no_eat）时也认。
        """
        limit_labels = {"忌吃", "no_eat", "禁忌"}
        recommend = [item.title for item in evidence.items if item.summary not in limit_labels]
        limit = [item.title for item in evidence.items if item.summary in limit_labels]

        lines: list[str] = []
        if recommend:
            shown = recommend[:MAX_LISTED_ITEMS]
            lines.append(
                LIST_TEMPLATES[QaType.FOOD_RECOMMEND_DISEASE][0].format(
                    name=interpretation.subject_name, items="、".join(shown)
                )
            )
        if limit:
            shown = limit[:MAX_LISTED_ITEMS]
            lines.append(
                LIST_TEMPLATES[QaType.FOOD_LIMIT_DISEASE][0].format(
                    name=interpretation.subject_name, items="、".join(shown)
                )
            )

        # 截断提示不进正文（同样的理由见 _list_body）
        return "".join(lines)

    @staticmethod
    def _compose_symptom_advice(interpretation: Interpretation, evidence: EvidenceBundle) -> str:
        """「XX 了怎么办」：一句接住 → 挂什么科 → 什么时候必须去。

        依据里同时有疾病名与科室名（靠 summary 里的关系名区分），但正文只用科室：
        疾病名回答的是「可能是什么病」，那是另一个问题的答案，混进来就把一句
        「怎么办」铺成了一张病名表。疾病名仍随依据返回，可在依据清单里追溯。

        版式是短的：一段话 + 两三条短句。用户是带着症状来问的，读长句的成本比平时高。
        """
        department_items = [item for item in evidence.items if _is_department_fact(item)]
        departments = _dedupe(item.title for item in department_items)

        lines: list[str] = [SYMPTOM_ADVICE_INTRO.format(name=interpretation.subject_name)]

        if departments:
            lines.append(
                SYMPTOM_ADVICE_DEPARTMENT_TEMPLATE.format(items="、".join(departments))
            )
        else:
            lines.append(SYMPTOM_ADVICE_NO_DEPARTMENT)

        # 就医时机按症状取：口腔溃疡能说「超过两周」，别的症状只能说「很久不好」
        lines.append(red_flags.seek_care_for(interpretation.subject_name))

        lines.append("")
        lines.append(SYMPTOM_ADVICE_NEXT_STEP)
        return "\n".join(lines) + "\n\n" + BOUNDARY_HINT

    @staticmethod
    def _compose_multi_step(
        interpretation: Interpretation, evidence: EvidenceBundle, focus: str = ""
    ) -> str:
        """多步作答：第一步的疾病清单 + 第二步针对那个疾病的饮食建议。

        第二步查询固定以「多步计划里的那个疾病」为对象（见 multi_step 的取舍），
        所以这里也按它组织措辞，不假装对所有疾病都查过饮食。

        注意不能按位置取「清单里的第一个疾病」：清单是按名字排的，
        第一个常常是罕见病，而饮食依据是第二步查另一个病得来的，
        两者对不上号，正文就会把别的病的饮食安到这个病头上（OBS-6）。
        """
        diseases = [item.title for item in evidence.items if not _is_diet_fact(item)]
        diet = [item for item in evidence.items if _is_diet_fact(item)]
        shown_diseases = diseases[:MAX_LISTED_ITEMS]

        lines = [
            LIST_TEMPLATES[QaType.SYMPTOM_TO_DISEASE][0].format(
                name=interpretation.subject_name, items="、".join(shown_diseases)
            )
        ]
        if not diet:
            return "".join(lines)

        disease = focus or (diseases[0] if diseases else "该疾病")
        recommend = [item.title for item in diet if item.summary not in {"no_eat", "忌吃", "禁忌"}]
        limit = [item.title for item in diet if item.summary in {"no_eat", "忌吃", "禁忌"}]
        if recommend:
            lines.append(
                f"以「{disease}」为例，饮食上可参考：{'、'.join(recommend[:MAX_LISTED_ITEMS])}。"
            )
        if limit:
            lines.append(
                f"同时应避免：{'、'.join(limit[:MAX_LISTED_ITEMS])}。"
            )
        return "\n".join(lines)

    @staticmethod
    def _compose_text(interpretation: Interpretation, evidence: EvidenceBundle) -> str:
        label = TEXT_LABELS[interpretation.qa_type]
        body = evidence.items[0].summary.strip()
        return f"「{interpretation.subject_name}」的{label}：{body}"

    @staticmethod
    def _compose_plain(evidence: EvidenceBundle) -> str:
        lines = [item.to_display() for item in evidence.items]
        return "从知识库中查到以下信息：" + "；".join(lines) + "。"
