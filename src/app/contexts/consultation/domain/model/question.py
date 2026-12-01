"""问题（Question）——值对象。

咨询人员提一次问就是造一个 Question。它自己负责两件事：
    1. 清洗输入（去首尾空白、全角空格）
    2. 守住最基本的合法性（非空、长度上限）

不合法的输入在进入领域的第一道关卡就被拦掉，后面的代码不用再判空。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.shared.errors import InvalidQuestionError

MAX_LENGTH = 500


@dataclass(frozen=True)
class Question:
    """一次咨询提问。"""

    text: str
    operator: str | None = None  # 提问的咨询人员，当前版本不做账号体系，可为空

    def __post_init__(self) -> None:
        cleaned = self._clean(self.text)

        if not cleaned:
            raise InvalidQuestionError("请先输入要咨询的问题。")
        if len(cleaned) > MAX_LENGTH:
            raise InvalidQuestionError(f"问题太长了，请控制在 {MAX_LENGTH} 字以内。")

        # frozen=True 的对象要用 object.__setattr__ 赋值
        object.__setattr__(self, "text", cleaned)

    @property
    def cache_key(self) -> str:
        """重复问题缓存的 Key。

        需求 8.10.1 要求「短时间内重复提交的相同问题复用回答」，
        所以判重只看去掉首尾空白后的问题文本，不看提问人。
        """
        return self.text

    def mentions(self, word: str) -> bool:
        return bool(word) and word in self.text

    @staticmethod
    def _clean(text: str) -> str:
        # 中文输入法常带全角空格，一并当成空白处理
        return (text or "").replace("\u3000", " ").strip()
