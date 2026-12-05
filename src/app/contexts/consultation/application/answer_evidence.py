"""用例：展开一条回答里被截断的依据（前端「查看更多」）。

回答本身只带得下前 N 条依据（一个症状可能关联上千种疾病），但用户需要
知道「剩下的还有哪些」。这里用回答落库时记下的「意图 + 主语」重放同一次
图谱查询，按页取回。

为什么重放查询而不是把全量依据塞进回答？
    - 全量写进记录和会话详情，会让每次打开历史都多传几十万字节；
    - 图谱是可更新的，重放拿到的是当前知识，比冻结一份旧名单更合理；
    - 翻页接口天然支持「加载更多」，不必一次把 1001 条都推给浏览器。

重放失败（图谱临时不可用、老记录没有 qa_type）时退化为只能翻已落库的依据，
至少不会 500——「查看更多」是增强能力，不能反过来拖垮主链路。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.contexts.consultation.domain.model.answer import Answer
from app.contexts.consultation.domain.model.evidence import Evidence
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.knowledge import KnowledgeGraphPort
from app.shared.errors import AnswerNotFoundError

logger = logging.getLogger(__name__)

MAX_PAGE = 500
DEFAULT_PAGE = 100


@dataclass(frozen=True)
class AnswerEvidencePage:
    """一页依据。total 是图谱真实命中数，与 items 条数无关。"""

    answer_id: str
    total: int
    offset: int
    limit: int
    items: list[Evidence]


class ExpandAnswerEvidence:
    def __init__(self, answers: AnswerRepository, knowledge: KnowledgeGraphPort) -> None:
        self._answers = answers
        self._knowledge = knowledge

    def has_more(self, answer: Answer) -> bool:
        """落库时说「另有 N 项」，现在去取还取得回来吗？

        回答是历史记录，依据是实时图谱：图谱重导、节点被删之后，旧的总数就失效了。
        「另有 N 项」这种提示必须**展示前**就确认能兑现——等用户点进去才发现是空的，
        比不提示更糟。

        只探一条（limit=1）：目的是判断「有没有」，不是把整页取回来。
        查询失败按「没有」处理——宁可少给一个入口，也不要给一个点开是空的入口。
        """
        # 翻页池里已经展示了多少条。不能用清单长度：清单里混着不参与翻页的
        # 条目（多步编排第二步的依据、文献摘录、召回补充），拿它当翻页位置
        # 会跳过几条疾病。
        shown = answer.page_items
        if answer.evidence.known_total <= shown:
            return False

        interpretation = _interpretation_of(answer.rag_trace)
        if interpretation is None:
            return False

        query_more = getattr(self._knowledge, "query_more", None)
        if not callable(query_more):
            return False

        try:
            items, _ = _replay(query_more, interpretation, start=shown, size=1)
        except Exception:
            logger.exception("校验「另有 N 项」失败，按没有处理：%s", answer.answer_id)
            return False
        return bool(items)

    def execute(
        self, answer_id: str, *, offset: int = 0, limit: int = DEFAULT_PAGE
    ) -> AnswerEvidencePage:
        answer = self._answers.get(answer_id)
        if answer is None:
            raise AnswerNotFoundError()

        size = max(1, min(int(limit), MAX_PAGE))
        total = answer.evidence.known_total
        # offset 有两种含义，按落库的清单推断：
        #   不大于池内已展示条数 → 调用方给的就是池内位置（直接翻页的用法）；
        #   更大 → 界面给的是「已展示条数」，而清单里混着不参与翻页的条目
        #     （多步编排第二步的依据、文献摘录、召回补充），要换算到池内位置，
        #     否则会跳过几条疾病——用户永远看不到，也没人知道少了什么。
        stored = len(answer.evidence.items)
        page_items = answer.page_items
        if int(offset) <= page_items:
            start = max(0, int(offset))
        else:
            start = page_items + max(0, int(offset) - stored)

        interpretation = _interpretation_of(answer.rag_trace)
        if interpretation is not None:
            query_more = getattr(self._knowledge, "query_more", None)
            if callable(query_more):
                try:
                    items, replayed_total = _replay(
                        query_more, interpretation, start=start, size=size
                    )
                except Exception:
                    logger.exception("展开依据失败，退化为已落库数据：%s", answer_id)
                else:
                    # 总数不能小于「已展示 + 本次取回」：图谱在两次查询之间被改过时，
                    # 重放出来的总数会比落库时小，照原样返回就会让前端显示
                    # 「共 30 项，已展示 34 项」这种自相矛盾的标头。
                    replayed_total = max(int(replayed_total or 0), start + len(items))
                    return AnswerEvidencePage(
                        answer_id=answer_id,
                        total=replayed_total or total,
                        offset=start,
                        limit=size,
                        items=items,
                    )

        items = answer.evidence.items[start:start + size]
        return AnswerEvidencePage(
            answer_id=answer_id,
            total=total,
            offset=start,
            limit=size,
            items=list(items),
        )


def _replay(query_more, interpretation: Interpretation, *, start: int, size: int) -> tuple[list, int]:
    """按「问法」顺序重放查询，把两问的依据当成一份连续清单来翻页。

    并列问句（药品的「治什么病」+「有哪些厂商」）落库时只存了主问法的总数，
    单问翻页翻到第一问末尾就断了；更糟的是把第一问的页码套到第二问上，
    翻出来的是空页，前端口径变成「共 24 项，已展示 30 项」。

    这里先取每一问的真实总数，再按 [start, start+size) 落到具体那一问去取，
    返回 (本页依据, 两问总数之和)。
    """
    questions = [interpretation.with_qa_type(qa_type) for qa_type in interpretation.qa_types]
    if len(questions) == 1:
        bundle = query_more(questions[0], offset=start, limit=size)
        return list(bundle.items), bundle.known_total

    items: list = []
    total = 0
    cursor = start
    for question in questions:
        # 先问总数：即便这一问没有本页内容，也要把它计入总数，否则「共 N 项」会偏小
        probe = query_more(question, offset=0, limit=1)
        section_total = probe.known_total
        total += section_total

        if len(items) >= size or cursor >= section_total:
            cursor = max(0, cursor - section_total)
            continue

        page = query_more(question, offset=cursor, limit=size - len(items))
        items.extend(page.items)
        cursor = 0

    return items, total


def _interpretation_of(trace: dict | None) -> Interpretation | None:
    """从落库轨迹还原「查的是谁、查什么」，用于重放图谱查询。"""
    data = trace or {}
    subject = str(data.get("subject_name") or "").strip()
    if not subject:
        return None
    try:
        qa_type = QaType(str(data.get("qa_type") or ""))
    except ValueError:
        return None
    if not qa_type.is_fixed:
        return None
    secondary: list[QaType] = []
    for raw in data.get("secondary_qa_types") or ():
        try:
            extra = QaType(str(raw))
        except ValueError:
            continue
        if extra.is_fixed and extra is not qa_type:
            secondary.append(extra)
    return Interpretation(
        subject_object=None,
        subject_name=subject,
        qa_type=qa_type,
        confidence=1.0,
        secondary_qa_types=tuple(dict.fromkeys(secondary)),
    )
