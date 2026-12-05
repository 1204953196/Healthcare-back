"""管理端问答排查用例。

回答本身是咨询侧的产物，但「答错了怎么定位」属于维护职责：
按问题/状态/提问人/会话/时间检索，详情里带检索轨迹、接地校验与依据清单。
数据来自 `qa_answer_records`；没开持久化时路由层已拒绝，不在这里静默返回空。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.contexts.consultation.domain.model.answer import Answer


class ListAnswers:
    def __init__(self, repository) -> None:
        self._repository = repository

    def execute(
        self,
        *,
        keyword: str = "",
        status: str = "",
        reliability: str = "",
        operator: str = "",
        conversation_id: str = "",
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        search = getattr(self._repository, "search", None)
        counter = getattr(self._repository, "count_search", None)
        if callable(search) and callable(counter):
            items = search(
                keyword=keyword,
                status=status,
                reliability=reliability,
                operator=operator,
                conversation_id=conversation_id,
                created_from=created_from,
                created_to=created_to,
                limit=limit,
                offset=offset,
            )
            total = counter(
                keyword=keyword,
                status=status,
                reliability=reliability,
                operator=operator,
                conversation_id=conversation_id,
                created_from=created_from,
                created_to=created_to,
            )
        else:
            # 测试替身 / 旧仓储：退化为最近的记录再内存过滤
            rows = self._repository.list_recent(200)
            items = [row for row in rows if _matches(row, keyword, status, reliability, operator)]
            total = len(items)
            items = items[offset:offset + limit]
        return {"total": int(total), "items": [_to_item(item) for item in items]}

    def detail(self, answer_id: str) -> dict | None:
        answer = self._repository.get(answer_id)
        return _to_detail(answer) if answer else None


class GetAnswer:
    def __init__(self, repository) -> None:
        self._repository = repository

    def detail(self, answer_id: str) -> dict | None:
        answer = self._repository.get(answer_id)
        return _to_detail(answer) if answer else None


def _matches(answer: Answer, keyword: str, status: str, reliability: str, operator: str) -> bool:
    needle = (keyword or "").strip().lower()
    if needle and not (
        needle in (answer.question or "").lower()
        or needle in (answer.content or "").lower()
        or needle in (answer.answer_id or "").lower()
    ):
        return False
    if status and answer.status.value != status:
        return False
    if reliability and answer.reliability.value != reliability:
        return False
    if operator and (answer.operator or "") != operator:
        return False
    return True


def _to_item(answer: Answer) -> dict:
    content = answer.content or ""
    return {
        "answer_id": answer.answer_id,
        "conversation_id": answer.conversation_id,
        "turn_index": answer.turn_index,
        "question": answer.question,
        "answer_preview": content[:240],
        "answer_status": answer.status.value,
        "reliability": answer.reliability.value,
        "notice": answer.notice,
        "operator": answer.operator,
        "used_model": answer.used_model,
        "interrupted": answer.interrupted,
        "created_at": answer.created_at,
        "trace": answer.rag_trace or {},
        "grounding": answer.grounding or {},
    }


def _to_detail(answer: Answer) -> dict:
    item = _to_item(answer)
    item.update(
        {
            "answer": answer.content or "",
            "evidence": [_evidence(item) for item in answer.evidence.items],
        }
    )
    return item


def _evidence(item: Any) -> dict:
    return {
        "kind": item.kind.value,
        "title": item.title,
        "summary": item.summary,
        "source": item.source,
        "chunk_id": item.chunk_id,
        "page": item.page,
        "score": item.score,
        "verified": item.verified,
    }
