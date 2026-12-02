"""会话（Conversation）——聚合根。

用户的真实动作是「一次完整咨询」——先问感冒吃什么药，再问「那孕妇能吃吗」，
逐轮拿到带依据的回答。会话是聚合根，轮次只是它下面的实体：

    Conversation（会话）
        └── Answer × n（轮次，按 turn_index 排序）

几条规则写在这里而不是用例层：无论从 HTTP、批量脚本还是以后的导出任务进来，
规则只能有一份。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# 会话标题的长度上限。列表里一行能放下的字数，多了会被截断成省略号
TITLE_MAX = 24

# 还没起标题时的占位。判断「要不要用第一条问题自动起名」靠它
UNTITLED = "新咨询"

_TITLE_NOISE = "？?！!。，,；;：:、\n\r\t "


def make_title(text: str, limit: int = TITLE_MAX) -> str:
    """用第一条问题生成会话标题。

    取前 24 个字，去掉标点。不用模型生成标题：多一次调用、多两秒延迟，
    而咨询人员扫列表时看的是关键词，前 24 字已经够辨认。
    """
    cleaned = (text or "").strip()
    for char in _TITLE_NOISE:
        cleaned = cleaned.replace(char, " ")
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return UNTITLED
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


@dataclass
class Conversation:
    """一次完整咨询。"""

    conversation_id: str
    title: str = UNTITLED
    operator: str = ""  # 发起咨询的咨询人员（当前无账号体系，仅作追溯）
    created_at: datetime | None = None
    updated_at: datetime | None = None

    turn_count: int = 0  # 已完成的轮次数，也是下一条轮次的序号来源
    last_question: str = ""  # 列表预览用，避免为了一行摘要去查轮次表

    # ---------------------------------------------------------------- 工厂
    @classmethod
    def start(
        cls,
        conversation_id: str,
        operator: str = "",
        title: str = "",
        now: datetime | None = None,
    ) -> "Conversation":
        moment = now or datetime.now()
        return cls(
            conversation_id=conversation_id,
            title=(title or "").strip() or UNTITLED,
            operator=(operator or "").strip(),
            created_at=moment,
            updated_at=moment,
        )

    # ---------------------------------------------------------------- 行为
    def append_turn(self, question: str, now: datetime | None = None) -> int:
        """登记一轮新问答，返回它的序号（从 1 开始）。

        序号在这里递增而不是查库取 max：会话是聚合根，轮次序号属于会话内部
        一致性边界，并发下也应该由会话自己说了算。
        """
        self.turn_count += 1
        self.last_question = (question or "").strip()[:200]
        self.updated_at = now or datetime.now()
        if self.title == UNTITLED:
            self.title = make_title(question)
        return self.turn_count

    def rename(self, title: str, now: datetime | None = None) -> None:
        cleaned = (title or "").strip()
        if not cleaned:
            raise ValueError("会话标题不能为空")
        self.title = cleaned[:60]
        self.updated_at = now or datetime.now()

    # ---------------------------------------------------------------- 判断
    @property
    def is_empty(self) -> bool:
        return self.turn_count == 0
