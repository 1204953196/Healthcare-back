"""重复问题缓存端口。

需求 8.10 / 12.4：缓存只是性能优化。拿不到、存不进都不影响问答，
所以这个端口的所有方法都不允许抛异常——实现方自己吞掉并记日志。

缓存的是「计算产出」而不是「业务记录」，原因见 CachedAnswer 的说明。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.cached_answer import CachedAnswer
from app.contexts.consultation.domain.port.health import DependencyStatus


class AnswerCache(Protocol):
    name: str

    def check(self) -> DependencyStatus:
        ...

    def get(self, question_text: str) -> CachedAnswer | None:
        """命中返回缓存结果，否则返回 None。"""
        ...

    def put(self, question_text: str, answer: CachedAnswer) -> None:
        """写入缓存，TTL 由实现方按配置决定。"""
        ...

    def clear(self) -> int:
        """清空全部条目，返回清掉的数量。

        管理端在知识 / 索引变更后调用。缓存是增强能力，这里同样不允许抛异常。
        """
        ...

    @property
    def size(self) -> int:
        """当前条目数，供管理端查看。"""
        ...
