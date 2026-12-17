"""구조화 대상 조회와 결과 저장 (`notices` · `scholarship_records`, docs `tech/erd/tables.md`).

테이블은 BE 마이그레이션이 만든다 (ADR-004) — DDL 없음, SQL 값은 모두 바인딩.
저장은 공고 한 건당 한 트랜잭션: 공고 행을 잠그고 → 관리자 수정본이 있으면 건너뜀 → 새 버전 INSERT →
`current_record_id`(복합 FK `(current_record_id, id) → scholarship_records (id, notice_id)`) +
`status` 갱신. 레코드는 항상 같은 `notice_id`로 넣으므로 복합 FK를 만족한다.
"""

from __future__ import annotations

import psycopg
from psycopg.types.json import Jsonb

from sejong_pipeline.structuring.postprocess import REASON_NOT_APPLICATION, Outcome
from sejong_pipeline.structuring.types import Notice, NoticeAttachmentText

SOURCES = ("kosaf_api", "sejong_board", "manual")

_SELECT = """
SELECT n.id::text, n.source, n.source_id, n.title, n.body_text,
       (n.posted_at AT TIME ZONE 'Asia/Seoul')::date, n.url, n.organization, n.attachments,
       n.content_hash
  FROM notices n
 WHERE n.notice_type = 'application'
   AND (n.status = 'collected' OR (n.status = 'failed' AND %(retry)s))
   AND (%(source)s::text IS NULL OR n.source = %(source)s)
   AND (%(ids)s::text[] IS NULL OR n.id::text = ANY(%(ids)s))
   AND NOT EXISTS (SELECT 1 FROM scholarship_records r
                    WHERE r.id = n.current_record_id AND r.structured_by = 'admin')
 ORDER BY n.posted_at DESC NULLS LAST, n.id
 LIMIT %(limit)s
"""


def _to_notice(row) -> Notice:
    (nid, source, source_id, title, body, posted, url, org, attachments, content_hash) = row
    atts = tuple(NoticeAttachmentText(a.get("name", ""), a["text"])
                 for a in (attachments or []) if isinstance(a, dict) and a.get("text"))
    return Notice(nid, source, source_id, title, body, posted, url, org, atts, content_hash)


def select_notices(conn: psycopg.Connection, *, source: str | None = None, limit: int = 10,
                   retry_failed: bool = False, ids: list[str] | None = None) -> list[Notice]:
    """구조화 대기(`collected`) 신청 공고. 관리자 수정본이 있는 공고는 제외한다."""
    rows = conn.execute(_SELECT, {"retry": retry_failed, "source": source, "ids": ids,
                                  "limit": limit}).fetchall()
    return [_to_notice(r) for r in rows]


def apply_outcome(conn: psycopg.Connection, notice: Notice, outcome: Outcome, model: str, *,
                  publish: bool = True) -> str:
    """결과를 저장하고 `published` · `hidden` · `failed` · `skipped_admin` · `skipped_changed`를 돌려준다.

    `publish=False`(LLM_MOCK 결과)면 게시하지 않고 상태를 `structured`로 둔다 (`structured`를 돌려준다)."""
    with conn.transaction():
        row = conn.execute(
            "SELECT n.content_hash, "
            "(SELECT r.structured_by::text FROM scholarship_records r "
            "  WHERE r.id = n.current_record_id) FROM notices n WHERE n.id = %s FOR UPDATE",
            (notice.id,)).fetchone()
        if row is None:
            return "skipped_changed"
        content_hash, current_by = row
        if current_by == "admin":
            return "skipped_admin"  # 관리자 수정본은 덮어쓰지 않는다 (스키마 §10-2)
        if notice.content_hash is not None and content_hash != notice.content_hash:
            return "skipped_changed"  # 구조화하는 사이 원문이 바뀜 — 다음 실행에서 다시
        if not outcome.ok:
            conn.execute("UPDATE notices SET status = 'failed', status_reason = %s, "
                         "updated_at = now() WHERE id = %s", (outcome.reason, notice.id))
            return "failed"
        version = conn.execute(
            "SELECT coalesce(max(version), 0) + 1 FROM scholarship_records WHERE notice_id = %s",
            (notice.id,)).fetchone()[0]
        rec_id = conn.execute(
            "INSERT INTO scholarship_records (notice_id, version, record, structured_by, model) "
            "VALUES (%s, %s, %s, 'llm', %s) RETURNING id",
            (notice.id, version, Jsonb(outcome.record), model)).fetchone()[0]
        hidden = outcome.reason == REASON_NOT_APPLICATION
        status = "structured" if not publish else "hidden" if hidden else "published"
        conn.execute(
            "UPDATE notices SET current_record_id = %s, status = %s::notice_status, "
            "status_reason = %s, updated_at = now() WHERE id = %s",
            (rec_id, status, REASON_NOT_APPLICATION if hidden else None, notice.id))
        return status
