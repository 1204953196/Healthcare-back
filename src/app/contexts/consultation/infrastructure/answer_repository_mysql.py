"""MySQL 仓储：把 Answer（会话中的一轮）映射到 qa_answer_records 表。

表是既有的（老版本留下的），改造后新增了 conversation_id / turn_index /
interrupted 三列，其余字段一一对应，不做改名。映射代码集中在这里，
实体里不出现任何列名——这是「数据模型」和「领域模型」的分界线。

evidence_json 现在存完整依据（含页码、相似度、chunk_id、是否已核验）。
早先只存了 kind/title/summary/source，会话详情页要还原引用角标，
少了这些字段就只能显示成一堆没有出处的文字。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from app.contexts.consultation.domain.model.answer import (
    Answer,
    AnswerStatus,
    Reliability,
)
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient

logger = logging.getLogger(__name__)

TABLE = "qa_answer_records"

INSERT_SQL = f"""
INSERT INTO {TABLE}
    (answer_id, conversation_id, turn_index, interrupted,
     question, answer, answer_status, reliability, notice, evidence_json, evidence_total,
     rag_trace_json, grounding_json, used_model, operator, created_at)
VALUES
    (%(answer_id)s, %(conversation_id)s, %(turn_index)s, %(interrupted)s,
     %(question)s, %(answer)s, %(answer_status)s, %(reliability)s, %(notice)s,
     %(evidence_json)s, %(evidence_total)s, %(rag_trace_json)s, %(grounding_json)s,
     %(used_model)s, %(operator)s, %(created_at)s)
ON DUPLICATE KEY UPDATE
    answer = VALUES(answer),
    answer_status = VALUES(answer_status),
    reliability = VALUES(reliability),
    notice = VALUES(notice),
    evidence_json = VALUES(evidence_json),
    evidence_total = VALUES(evidence_total),
    rag_trace_json = VALUES(rag_trace_json),
    grounding_json = VALUES(grounding_json),
    used_model = VALUES(used_model),
    interrupted = VALUES(interrupted)
"""


class MySQLAnswerRepository:
    def __init__(self, client: MySQLClient) -> None:
        self._client = client

    def save(self, answer: Answer) -> None:
        self._client.execute(INSERT_SQL, self._to_row(answer))

    def get(self, answer_id: str) -> Answer | None:
        row = self._client.query_one(f"SELECT * FROM {TABLE} WHERE answer_id = %s", (answer_id,))
        return self._to_answer(row) if row else None

    def list_recent(self, limit: int = 20) -> list[Answer]:
        rows = self._client.query(
            f"SELECT * FROM {TABLE} ORDER BY created_at DESC LIMIT %s", (limit,)
        )
        return [self._to_answer(row) for row in rows]

    def list_by_conversation(self, conversation_id: str) -> list[Answer]:
        rows = self._client.query(
            f"SELECT * FROM {TABLE} WHERE conversation_id = %s ORDER BY turn_index ASC, created_at ASC",
            (conversation_id,),
        )
        return [self._to_answer(row) for row in rows]

    def search(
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
    ) -> list[Answer]:
        """管理端问答排查：按问题/回答、状态、提问人、会话与时间范围过滤。"""
        where, params = _build_filters(
            keyword=keyword,
            status=status,
            reliability=reliability,
            operator=operator,
            conversation_id=conversation_id,
            created_from=created_from,
            created_to=created_to,
        )
        safe_limit = max(1, min(int(limit), 200))
        rows = self._client.query(
            f"SELECT * FROM {TABLE}{where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
            (*params, safe_limit, max(0, int(offset))),
        )
        return [self._to_answer(row) for row in rows]

    def count_search(
        self,
        *,
        keyword: str = "",
        status: str = "",
        reliability: str = "",
        operator: str = "",
        conversation_id: str = "",
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> int:
        where, params = _build_filters(
            keyword=keyword,
            status=status,
            reliability=reliability,
            operator=operator,
            conversation_id=conversation_id,
            created_from=created_from,
            created_to=created_to,
        )
        row = self._client.query_one(f"SELECT COUNT(*) AS total FROM {TABLE}{where}", params)
        return int(row["total"]) if row else 0

    def delete_by_conversation(self, conversation_id: str) -> int:
        return self._client.execute(
            f"DELETE FROM {TABLE} WHERE conversation_id = %s", (conversation_id,)
        )

    # ------------------------------------------------------------------ 映射
    @staticmethod
    def _to_row(answer: Answer) -> dict:
        return {
            "answer_id": answer.answer_id,
            "conversation_id": answer.conversation_id or None,
            "turn_index": answer.turn_index or 0,
            "interrupted": 1 if answer.interrupted else 0,
            "question": answer.question,
            "answer": answer.content,
            "answer_status": answer.status.value,
            "reliability": answer.reliability.value,
            "notice": answer.notice,
            "evidence_json": json.dumps(
                [
                    {
                        "kind": item.kind.value,
                        "title": item.title,
                        "summary": item.summary,
                        "source": item.source,
                        "chunk_id": item.chunk_id,
                        "page": item.page,
                        "score": item.score,
                        "verified": item.verified,
                    }
                    for item in answer.evidence.items
                ],
                ensure_ascii=False,
            ),
            # 真实命中总数必须一起落库：历史会话再打开时，「另有 N 项未列出」
            # 和「查看更多」都靠它，不能只存展示出来的那 30 条。
            "evidence_total": answer.evidence.total,
            "operator": answer.operator or None,
            "created_at": answer.created_at or datetime.now(),
            "rag_trace_json": (
                json.dumps(answer.rag_trace, ensure_ascii=False) if answer.rag_trace else None
            ),
            "grounding_json": (
                json.dumps(answer.grounding, ensure_ascii=False) if answer.grounding else None
            ),
            "used_model": 1 if answer.used_model else 0,
        }

    @staticmethod
    def _to_answer(row: dict) -> Answer:
        return Answer(
            answer_id=row["answer_id"],
            conversation_id=row.get("conversation_id") or "",
            turn_index=row.get("turn_index") or 0,
            interrupted=bool(row.get("interrupted")),
            question=row["question"],
            content=row["answer"],
            status=AnswerStatus(row["answer_status"]),
            reliability=Reliability(row["reliability"]),
            notice=row.get("notice") or "",
            evidence=_decode_evidence(row.get("evidence_json"), row.get("evidence_total")),
            operator=row.get("operator") or "",
            created_at=row.get("created_at"),
            rag_trace=_decode_mapping(row.get("rag_trace_json")),
            grounding=_decode_mapping(row.get("grounding_json")),
            used_model=bool(row.get("used_model")),
        )


def _build_filters(
    *,
    keyword: str = "",
    status: str = "",
    reliability: str = "",
    operator: str = "",
    conversation_id: str = "",
    created_from: datetime | None = None,
    created_to: datetime | None = None,
) -> tuple[str, tuple]:
    clauses: list[str] = []
    params: list = []
    needle = (keyword or "").strip()
    if needle:
        clauses.append("(question LIKE %s OR answer LIKE %s OR answer_id LIKE %s)")
        like = f"%{needle}%"
        params.extend([like, like, like])
    if (status or "").strip():
        clauses.append("answer_status = %s")
        params.append(status.strip())
    if (reliability or "").strip():
        clauses.append("reliability = %s")
        params.append(reliability.strip())
    if (operator or "").strip():
        clauses.append("operator = %s")
        params.append(operator.strip())
    if (conversation_id or "").strip():
        clauses.append("conversation_id = %s")
        params.append(conversation_id.strip())
    if created_from is not None:
        clauses.append("created_at >= %s")
        params.append(created_from)
    if created_to is not None:
        clauses.append("created_at <= %s")
        params.append(created_to)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, tuple(params)


def _decode_mapping(raw: str | None) -> dict:
    """解析 JSON 对象字段；历史脏数据按空对象处理，不影响整条记录。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("JSON 字段解析失败，已忽略：%r", str(raw)[:50])
        return {}
    return value if isinstance(value, dict) else {}


def _decode_evidence(raw: str | None, total: int | None = None) -> EvidenceBundle:
    """解析证据字段。历史脏数据不该让整条记录读不出来。"""
    if not raw:
        return EvidenceBundle(total=total)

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
                chunk_id=item.get("chunk_id") or "",
                page=int(item.get("page") or 0),
                score=float(item.get("score") or 0.0),
                # 老数据没有这个字段。默认按「已核验」读，是因为它们全部来自
                # 图谱年代的记录；新写入的数据一定带明确值。
                verified=bool(item.get("verified", True)),
            )
            for item in items
        ],
        total=int(total) if total is not None else None,
    )
