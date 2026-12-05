"""领域服务：回答落地校验（grounding check）。

检索增强生成最怕的不是「答不出」，而是「答得很像」。模型拿到几段资料后，
很容易顺手补上资料里没有的剂量、百分比、禁忌——读起来毫无破绽，风险全在
下游。提示词能降低概率，但不能替代校验，所以生成之后必须回检一次：

    引用是否有效    回答里写了 [3]，上下文却只有 2 条 → 编号是编的
    结论是否有交集  整段回答和上下文几乎没有共同表述 → 大概率是模型自由发挥
    数字是否可溯源  出现「每日 3 次」「有效率 92%」，依据里却没有 → 高风险

判定结果不直接丢掉回答（那会把可用信息也一起丢掉），而是**降级可靠性并提示
人工核对**——这比一句通顺的假话安全得多。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# 模型常见的两种引用写法：[1] 和 【1】
CITATION_PATTERN = re.compile(r"[\[【]\s*(\d{1,2})\s*[\]】]")

# 数字 + 可选单位/百分号。剂量、疗程、概率都藏在这里
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")

# 中文没有空格，字面重合度用字二元组衡量（信息检索里的通行做法）
_STRIP = re.compile(r"[\s，。；：、,.;:!?！？（）()\[\]【】\"'“”‘’]")

Verdict = Literal["grounded", "weak", "ungrounded"]


@dataclass(frozen=True)
class GroundingReport:
    cited: tuple[int, ...] = ()  # 有效引用编号
    invalid: tuple[int, ...] = ()  # 越界/不存在的编号
    unsupported_numbers: tuple[str, ...] = ()  # 上下文中找不到的数字
    overlap: float = 0.0  # 回答与上下文的字面重合度 0~1
    verdict: Verdict = "grounded"
    # 校验本身是否完整跑完。校验器自身异常时为 False：不能因为「没校验」就
    # 把回答丢掉（用户已经看到正文了），但必须标注并降级可靠性（TC-032）。
    checked: bool = True
    # 未完成的原因，只进日志，不对外展示（避免暴露内部异常信息）。
    unchecked_reason: str = ""

    @classmethod
    def unverified(cls, reason: str = "") -> "GroundingReport":
        """校验未完成时的报告：不允许冒充 grounded。"""
        return cls(
            verdict="weak",
            overlap=0.0,
            checked=False,
            unchecked_reason=(reason or "")[:200],
        )

    @property
    def needs_review(self) -> bool:
        return not self.checked or self.verdict != "grounded"

    def notice(self) -> str:
        """给咨询人员看的一句话。不提技术细节，只说清「哪里需要核对」。"""
        if not self.checked:
            return "依据校验未完成，本条回答未能自动核对与依据的对应关系，请人工重点核对后使用。"
        if self.verdict == "grounded":
            return ""
        problems: list[str] = []
        if self.invalid:
            problems.append("引用了不存在的资料编号")
        if self.unsupported_numbers:
            problems.append("出现依据中没有的具体数值")
        if not problems and self.overlap < 0.2:
            problems.append("表述与所列依据重合度偏低")
        detail = "、".join(problems) or "部分表述缺少依据支撑"
        return f"模型回答与依据的对应关系偏弱（{detail}），请重点核对后使用。"

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "cited": list(self.cited),
            "invalid": list(self.invalid),
            "unsupported_numbers": list(self.unsupported_numbers),
            "overlap": round(self.overlap, 4),
            "checked": self.checked,
        }


class GroundingChecker:
    """生成结果回检。纯函数式，无外部依赖，可单测。"""

    def __init__(
        self,
        *,
        min_overlap: float = 0.18,
        max_unsupported_ratio: float = 0.34,
    ) -> None:
        self._min_overlap = min_overlap
        self._max_unsupported_ratio = max_unsupported_ratio

    def check(
        self,
        answer: str,
        context_text: str,
        evidence_count: int,
        *,
        strict: bool = True,
    ) -> GroundingReport:
        """strict=True 用于上下文里含文献摘录的场景。

        为什么分档？图谱依据往往只是「实体名 + 关系名」，文本极短，
        模型把它组织成一句话必然没有字面重合——拿重合度去要求它，
        等于把所有正常回答都判成「不可信」。所以：
            含文献（strict）   → 引用、重合度、数字三样都查
            纯图谱（非 strict）→ 只查「编造编号」和「编造数值」，
                                 这两项不依赖上下文长度，误报率低
        """
        text = (answer or "").strip()
        if not text:
            return GroundingReport(verdict="ungrounded")

        cited = tuple(sorted({int(m) for m in CITATION_PATTERN.findall(text)}))
        valid = tuple(index for index in cited if 1 <= index <= evidence_count)
        invalid = tuple(index for index in cited if not (1 <= index <= evidence_count))

        overlap = _overlap(text, context_text)

        # 先把 [12] 这类引用标记剔掉，否则「引用了第 12 条」会被当成编造了数字 12
        body = CITATION_PATTERN.sub("", text)
        numbers = _numbers(body)
        unsupported = tuple(number for number in numbers if not _supported(number, context_text))
        unsupported_ratio = len(unsupported) / len(numbers) if numbers else 0.0

        if invalid or unsupported_ratio > self._max_unsupported_ratio:
            verdict: Verdict = "ungrounded"
        elif not strict:
            # 纯图谱上下文：只保留上面两条硬指标
            verdict = "weak" if unsupported else "grounded"
        elif not valid and overlap < self._min_overlap:
            verdict = "ungrounded"
        elif unsupported or overlap < self._min_overlap * 1.6 or (evidence_count > 1 and not valid):
            verdict = "weak"
        else:
            verdict = "grounded"

        return GroundingReport(
            cited=valid,
            invalid=invalid,
            unsupported_numbers=unsupported,
            overlap=overlap,
            verdict=verdict,
        )


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #
def _normalize(text: str) -> str:
    return _STRIP.sub("", text or "")


def _bigrams(text: str) -> set[str]:
    normalized = _normalize(text)
    return {normalized[i : i + 2] for i in range(len(normalized) - 1)}


def _overlap(answer: str, context: str) -> float:
    """回答的字二元组有多大比例能在上下文里找到。

    用「回答侧覆盖率」而不是 Jaccard：回答本来就该是上下文的子集，
    上下文比回答长得多，Jaccard 会被分母稀释，永远判成不合格。
    """
    answer_grams = _bigrams(answer)
    if not answer_grams:
        return 0.0
    context_grams = _bigrams(context)
    if not context_grams:
        return 0.0
    return len(answer_grams & context_grams) / len(answer_grams)


def _numbers(text: str) -> list[str]:
    """抽出需要溯源的数字。

    单字序号（1. 2. 3. 分点）不算——那是排版，不是事实。
    只保留两位数以上或带小数点的，避免「一天喝 8 杯水」这种合理常识被误报。
    """
    found: list[str] = []
    for match in NUMBER_PATTERN.finditer(text or ""):
        raw = match.group(0)
        if "." in raw or len(raw) >= 2:
            found.append(raw)
    return list(dict.fromkeys(found))


def _supported(number: str, context: str) -> bool:
    if not context:
        return False
    if number in context:
        return True
    # 「92%」和「92.0%」都该算命中；同时避免「3」命中「13」
    try:
        value = float(number)
    except ValueError:
        return False
    for match in NUMBER_PATTERN.finditer(context):
        try:
            if abs(float(match.group(0)) - value) < 1e-9:
                return True
        except ValueError:
            continue
    return False
