"""领域服务：多轮对话的「记忆」。

多轮里有两件事必须处理，否则第二轮开始就会答歪：

1. **上下文窗口。** 不能把所有历史都塞进提示词——咨询一段感冒用药可能聊十轮，
   全塞进去会挤掉检索到的文献（那才是事实来源），还会让模型跑偏。
   所以只取最近若干轮，且按字数预算从旧到新裁。

2. **指代消解。** 用户说「那孕妇能吃吗」「它有什么症状」，句子本身不完整。
   检索和实体识别都需要一个能独立成立的问句，因此这里把上一轮的主题补回去。

为什么用规则而不是让模型改写？改写要多一次调用、多一到两秒延迟，而医疗咨询的
追问形态高度集中（指代词 + 省略主语）。规则能覆盖绝大多数情况，剩下的靠
「把上一轮问题一起给模型」兜底。真要提高上限，把这个类换成调模型的实现即可——
它的位置（应用层编排里、管道之前）就是为这种替换留的。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contexts.consultation.domain.service.intent_rules import is_population_self_contained

# 指代词。中文没有词边界，「其它」里的「它」要单独排掉，否则「其它注意事项」
# 会被误判成追问。这类误判的代价只是多带上一轮问题，不至于答错，所以规则可以粗一点。
PRONOUN_HINTS: tuple[str, ...] = (
    "它",
    "这个",
    "那个",
    "这病",
    "那病",
    "该病",
    "此病",
    "这种",
    "那样",
    "上述",
    "上面",
    "刚才",
    "前面说",
    "同样的",
)

# 以这些词开头，几乎一定是接着上一轮说
CONTINUATION_PREFIXES: tuple[str, ...] = (
    "那",
    "那么",
    "还有",
    "另外",
    "再",
    "如果",
    "要是",
    "换成",
    "改成",
    "为什么",
    "多久",
    "怎么办",
)

# 这些复合词里含有指代字，但不是指代
FALSE_FRIENDS: tuple[str, ...] = ("其它", "其他", "他汀", "它项")

# 改写追问时，「主题句」与「本轮原话」之间的分隔符。
# 分类器（QuestionClassifier）靠它把两段拆开：意图只看本轮，
# 实体与主题看整句——这是多轮里最容易出错的一处，所以把分隔符放在这里，
# 让「拼」和「拆」共用同一个常量，而不是各自 split(" ")。
#
# 为什么不是空格？因为用户自己会打空格：「我今天头很晕 这是怎么啦」。
# 用空格当分隔符时，这句话被拆成「主题句=我今天头很晕」+「追问=这是怎么啦」，
# 前半句（真正的主诉）在改写检索串时被整段丢掉，问题于是被判成「没听懂」。
# 这里改用用户打不出来的控制字符（U+001F 单元分隔符），
# 内部拼接永远不会和用户输入撞上。
ANCHOR_SEPARATOR = "\u001f"


def join_anchor(anchor: str, text: str) -> str:
    """把「主题句」和「本轮追问」拼成一句。拼与拆必须共用同一个分隔符。"""
    return f"{anchor}{ANCHOR_SEPARATOR}{text}"


def split_anchor(text: str) -> tuple[str, str]:
    """把「主题句 + 本轮追问」拆成两段。

    不是追问改写出来的句子（没有分隔符）时，两段都返回原句——
    调用方不必为「单轮问题」单独写一条分支。

    只按第一个分隔符切：用户自己打的空格留在追问段里，不影响实体识别；
    主题句取第一段，是因为 anchor 本身是一句完整的问题，不会含分隔符。
    """
    cleaned = (text or "").strip()
    if ANCHOR_SEPARATOR not in cleaned:
        return cleaned, cleaned

    anchor, _, current = cleaned.partition(ANCHOR_SEPARATOR)
    anchor = anchor.strip()
    current = current.strip()
    if not anchor or not current:
        return cleaned, cleaned
    return anchor, current



@dataclass(frozen=True)
class MemoryTurn:
    """一轮已完成的问答，历史窗口的最小单位。"""

    question: str
    answer: str


class ConversationMemory:
    def __init__(self, max_turns: int = 6, char_budget: int = 1200) -> None:
        self._max_turns = max(1, max_turns)
        self._char_budget = max(200, char_budget)

    def configure(self, *, max_turns: int | None = None, char_budget: int | None = None) -> None:
        """管理端修改多轮参数后立即生效。"""
        if max_turns is not None:
            self._max_turns = max(1, int(max_turns))
        if char_budget is not None:
            self._char_budget = max(200, int(char_budget))

    # ------------------------------------------------------------------ 窗口
    def window(self, turns: list[MemoryTurn]) -> list[MemoryTurn]:
        """取最近若干轮，按字数预算裁剪。

        裁剪从最旧的一轮开始丢：越近的对话越可能包含「它」的指向。
        但至少保留一轮——一条历史都不给，指代就彻底无从判断了。
        """
        recent = [turn for turn in turns if (turn.question or "").strip()][-self._max_turns :]

        kept: list[MemoryTurn] = []
        used = 0
        for turn in reversed(recent):
            cost = len(turn.question or "") + len(turn.answer or "")
            if kept and used + cost > self._char_budget:
                break
            kept.append(turn)
            used += cost
        return list(reversed(kept))

    # ------------------------------------------------------------ 指代消解
    def needs_context(self, text: str) -> bool:
        cleaned = self._strip_false_friends(text or "").strip()
        if not cleaned:
            return False
        if any(hint in cleaned for hint in PRONOUN_HINTS):
            return True
        if cleaned.startswith(CONTINUATION_PREFIXES):
            return True
        # 「那饮食呢」「用药呢」这类极短追问
        return cleaned.endswith("呢") and len(cleaned) <= 20

    def standalone(
        self, text: str, turns: list[MemoryTurn], *, anchor: str | None = None
    ) -> str:
        """把追问补成能独立成立的问题。

        补的是**主题句**，不是全部历史：检索和实体识别只需要知道「在说哪个对象」，
        把整段对话拼进去反而会让检索串变脏。

        找不到可用的主题句（历史里全是「那呢」这种）就原样返回，
        让管道按开放式问题处理——总比硬拼一句错的好。

        这里用 force=True：needs_context 已经确认它是追问（带「那 / 它 / 呢」），
        此时不能再因为句子里出现「孕妇 + 能吃 X」就当成新主题——
        「那孕妇能吃盐吗」的对象是上一轮的高血压，「盐」只是被问的东西。

        anchor 由上层给定（见 ChatTurn._topic_anchor）：它能用实体词典判断
        「哪一句历史问话真的点了名」。不传时退回纯规则找主题句，供单测与
        不接实体词典的调用方使用。
        """
        cleaned = (text or "").strip()
        if not cleaned or not turns or not self.needs_context(cleaned):
            return cleaned
        return self.anchored(cleaned, turns, force=True, anchor=anchor)

    def anchored(
        self,
        text: str,
        turns: list[MemoryTurn],
        *,
        force: bool = False,
        anchor: str | None = None,
    ) -> str:
        """无条件补上上一轮的主题（standalone 的强制版）。

        有些追问不带「那 / 它 / 呢」这类标记——「孕妇能吃吗」「有什么副作用」，
        规则判断不出来。这类句子只能由上层按「它自己点不出对象」来触发，
        见 ChatTurn._question。

        但「人群 + 对象」都点明了的句子（「孕妇能吃杏仁吗」）不是追问，
        而是带着人群限定的新主题。拼上一轮疾病会把两者错误绑定，
        所以这类句子一律不补锚点。

        force=True 表示「上层已经确认这句话自己点不出对象」——
        「那孕妇能吃盐吗」有人群也有「能吃盐」，但图谱里没有「盐」，
        它仍然是追问。此时必须补上锚点，否则上文就丢了。

        anchor 显式传入时（哪怕是空串）就完全按它来，不再自己翻历史：
        「哪一句才是这一轮的上下文主题」需要实体词典才能判断，而那是
        调用方（ChatTurn）才知道的能力。空串表示「历史里没有可承接的对象」，
        此时原样返回，不要把一句同样点不出对象的问话当成主题拼上去。
        """
        cleaned = (text or "").strip()
        if not cleaned or not turns:
            return cleaned

        if not force and is_population_self_contained(cleaned):
            return cleaned

        topic = self._anchor(turns) if anchor is None else anchor
        if not topic:
            return cleaned
        return join_anchor(topic, cleaned)

    def as_pairs(self, turns: list[MemoryTurn]) -> tuple[tuple[str, str], ...]:
        """给生成器用的历史对。已按窗口裁过。"""
        return tuple((turn.question, turn.answer) for turn in turns)

    # ------------------------------------------------------------------ 内部
    def _anchor(self, turns: list[MemoryTurn]) -> str:
        """往回找第一个「自己就能成立」的问题，作为追问的主题。"""
        for turn in reversed(turns):
            question = (turn.question or "").strip()
            if question and not self.needs_context(question):
                return question
        return (turns[-1].question or "").strip() if turns else ""

    @staticmethod
    def _strip_false_friends(text: str) -> str:
        cleaned = text
        for word in FALSE_FRIENDS:
            cleaned = cleaned.replace(word, "")
        return cleaned
