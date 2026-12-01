"""MySQL 仓储：把 Answer 聚合映射到 qa_answer_records 表。

表是既有的（老版本留下的），字段一一对应，不做改名。
映射代码集中在这里，实体里不出现任何列名——这是「数据模型」和「领域模型」的分界线。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from app.contexts.consultation.domain.model.answer import (
    Answer,
    AnswerStatus,
    Reliability,
    ReviewStatus,
)
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient

logger = logging.getLogger(__name__)

TABLE = "qa_answer_records"

INSERT_SQL = f"""
INSERT INTO {TABLE}
    (answer_id, question, answer, answer_status, reliability, notice, evidence_json,
     operator, review_status, final_reply, reviewer, reviewed_at, created_at)
VALUES
    (%(answer_id)s, %(question)s, %(answer)s, %(answer_status)s, %(reliability)s, %(notice)s,
     %(evidence_json)s, %(operator)s, %(review_status)s, %(final_reply)s, %(reviewer)s,
     %(reviewed_at)s, %(created_at)s)
ON DUPLICATE KEY UPDATE
    answer = VALUES(answer),
    answer_status = VALUES(answer_status),
    reliability = VALUES(reliability),
    notice = VALUES(notice),
    evidence_json = VALUES(evidence_json),
    review_status = VALUES(review_status),
    final_reply = VALUES(final_reply),
    reviewer = VALUES(reviewer),
    reviewed_at = VALUES(reviewed_at)
"""


class MySQLAnswerRepository:
    def __init__(self, client: MySQLClient) -> None:
        self._client = client

    def save(self, answer: Answer) -> None:
        self._client.execute(INSERT_SQL, self._to_row(answer))

    def update_review(self, answer: Answer) -> None:
        self._client.execute(
            f"UPDATE {TABLE} SET review_status = %s, final_reply = %s, reviewer = %s, reviewed_at = %s "
            f"WHERE answer_id = %s",
            (
                answer.review_status.value,
                answer.final_reply,
                answer.reviewer,
                answer.reviewed_at,
                answer.answer_id,
            ),
        )

    def get(self, answer_id: str) -> Answer | None:
        row = self._client.query_one(f"SELECT * FROM {TABLE} WHERE answer_id = %s", (answer_id,))
        return self._to_answer(row) if row else None

    def list_recent(self, limit: int = 20, review_status: ReviewStatus | None = None) -> list[Answer]:
        if review_status is None:
            rows = self._client.query(
                f"SELECT * FROM {TABLE} ORDER BY created_at DESC LIMIT %s", (limit,)
            )
        else:
            rows = self._client.query(
                f"SELECT * FROM {TABLE} WHERE review_status = %s ORDER BY created_at DESC LIMIT %s",
                (review_status.value, limit),
            )
        return [self._to_answer(row) for row in rows]

    # ------------------------------------------------------------------ 映射
    @staticmethod
    def _to_row(answer: Answer) -> dict:
        return {
            "answer_id": answer.answer_id,
            "question": answer.question,
            "answer": answer.content,
            "answer_status": answer.status.value,
            "reliability": answer.reliability.value,
            "notice": answer.notice,
            "evidence_json": json.dumps(
                [
                    {"kind": item.kind.value, "title": item.title, "summary": item.summary, "source": item.source}
                    for item in answer.evidence.items
                ],
                ensure_ascii=False,
            ),
            "operator": answer.operator or None,
            "review_status": answer.review_status.value,
            "final_reply": answer.final_reply,
            "reviewer": answer.reviewer or None,
            "reviewed_at": answer.reviewed_at,
            "created_at": answer.created_at or datetime.now(),
        }

    @staticmethod
    def _to_answer(row: dict) -> Answer:
        return Answer(
            answer_id=row["answer_id"],
            question=row["question"],
            content=row["answer"],
            status=AnswerStatus(row["answer_status"]),
            reliability=Reliability(row["reliability"]),
            notice=row.get("notice") or "",
            evidence=_decode_evidence(row.get("evidence_json")),
            operator=row.get("operator") or "",
            review_status=ReviewStatus(row["review_status"]),
            final_reply=row.get("final_reply") or "",
            reviewer=row.get("reviewer") or "",
            reviewed_at=row.get("reviewed_at"),
            created_at=row.get("created_at"),
        )


def _decode_evidence(raw: str | None) -> EvidenceBundle:
    """解析证据字段。历史脏数据不该让整条记录读不出来。"""
    if not raw:
        return EvidenceBundle()

    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("证据字段解析失败，已忽略：%r", raw[:50] if raw else raw)
        return EvidenceBundle()

    return EvidenceBundle(
        items=[
            Evidence(
                kind=EvidenceKind(item.get("kind", EvidenceKind.GRAPH.value)),
                title=item.get("title", ""),
                summary=item.get("summary", ""),
                source=item.get("source", ""),
            )
            for item in items
        ]
    )
