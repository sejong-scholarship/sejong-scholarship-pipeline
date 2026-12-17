"""DB 저장소 — `notices` 테이블 (docs `tech/erd/tables.md`, ADR-004).

테이블은 BE Prisma 마이그레이션이 만든다. 여기서는 DDL을 실행하지 않고 SQL 값은 모두 파라미터
바인딩으로 넘긴다. `NoticeStore`(파일 저장소와 같은 인터페이스)를 구현한다.

upsert 규칙 (`(source, source_id)` 기준):
- 새 글: 삽입.
- 해시 같음: `fetched_at`만 갱신.
- 해시 다름: 본문·첨부·해시·분류 갱신. 그리고
  - `current_record_id`가 있고 그 레코드가 관리자 수정본(`structured_by = admin`)이면 `needs_review = true`
    (상태·사유·구조화 결과는 그대로),
  - 레코드가 LLM 버전이면 `status = collected`(재구조화 대기),
  - 레코드가 없으면: 현재 `hidden`이고 `status_reason`이 수집기 사유(`not_application`·`not_target`)가
    아니면 관리자가 숨긴 글이라 상태·사유를 그대로 둔다 (BE ADN-4는 사유를 자유 문자열 또는 null로
    쓴다). 그 외(`collected`·`failed`·수집기 사유의 `hidden`)는 새 원문으로 다시 분류한다.
- 숨길 사유가 있으면(`hidden_reason` — 예: 한국장학재단 대상 아님 `not_target`, 또는
  `notice_type != application`이면 `not_application`) 위(관리자 숨김·관리자 수정본 제외)와 상관없이
  `status = hidden` + `status_reason`. 상태를 그대로 두는 경우 `status_reason`도 그대로 둔다.
- `only_if_newer`(import-files): 파일의 `fetched_at`이 DB보다 새로울 때만 갱신한다.

연결은 autocommit이고, 한 글의 읽기-쓰기는 `conn.transaction()` 안에서 행을 잠그고 한다.
"""

from __future__ import annotations

import json
import logging
import pathlib
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta, timezone

import psycopg
from psycopg.types.json import Jsonb

from sejong_pipeline.sources.base import Attachment, RawNotice
from sejong_pipeline.store import ChangeStatus, detect_change

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
NOT_APPLICATION = "not_application"
NOT_TARGET = "not_target"
COLLECTOR_REASONS = frozenset({NOT_APPLICATION, NOT_TARGET})  # 수집기가 붙이는 hidden 사유

_SELECT = """
SELECT n.id, n.url, n.title, n.organization, (n.posted_at AT TIME ZONE 'Asia/Seoul')::date,
       n.body_text, n.attachments, n.fetched_at, n.content_hash, n.current_record_id,
       (SELECT r.structured_by::text FROM scholarship_records r WHERE r.id = n.current_record_id),
       n.status::text, n.status_reason
  FROM notices n WHERE n.source = %s AND n.source_id = %s
"""

_INSERT = """
INSERT INTO notices (source, source_id, url, title, organization, posted_at, notice_type,
                     body_text, attachments, content_hash, status, status_reason, fetched_at,
                     first_seen_at)
VALUES (%s, %s, %s, %s, %s, %s, %s::notice_type, %s, %s, %s, %s::notice_status, %s, %s,
        coalesce(%s, now()))
ON CONFLICT (source, source_id) DO NOTHING
"""

_UPDATE = """
UPDATE notices
   SET url = %s, title = %s, organization = %s, posted_at = %s, notice_type = %s::notice_type,
       body_text = %s, attachments = %s, content_hash = %s, fetched_at = %s, updated_at = now(),
       status = coalesce(%s::notice_status, status), status_reason = %s,
       needs_review = needs_review OR %s
 WHERE id = %s
"""


class DbNotReady(RuntimeError):
    """`notices`·`scholarship_records`가 없다 — BE 마이그레이션 미적용."""


def tables_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass('notices') IS NOT NULL "
                       "AND to_regclass('scholarship_records') IS NOT NULL").fetchone()
    return bool(row[0])


def connect(url: str) -> psycopg.Connection:
    conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
    if not tables_ready(conn):
        conn.close()
        raise DbNotReady("notices·scholarship_records 테이블이 없다 — BE 마이그레이션을 먼저 "
                         "적용한다 (ADR-004)")
    return conn


def _posted_at(d: date | None) -> datetime | None:
    return datetime.combine(d, time.min, tzinfo=KST) if d else None


def _attachments_json(attachments: list[Attachment]) -> list[dict]:
    return [{k: v for k, v in asdict(a).items() if v not in (None, "")} for a in attachments]


def _attachments_from_json(items: list[dict] | None) -> list[Attachment]:
    return [Attachment(name=a.get("name", ""), url=a.get("url") or "", kind=a.get("kind", "other"),
                       text=a.get("text"), skipped_reason=a.get("skipped_reason"))
            for a in items or []]


def hide_reason(notice: RawNotice, notice_type: str) -> str | None:
    """학생에게 보이지 않게 둘 사유 (출처가 정한 사유가 먼저, 다음이 신청 공고 아님)."""
    if notice.hidden_reason:
        return notice.hidden_reason
    return None if notice_type == "application" else NOT_APPLICATION


class DbNoticeStore:
    def __init__(self, conn: psycopg.Connection):
        self.conn = conn

    def get(self, source_type: str, source_id: str) -> RawNotice | None:
        row = self.conn.execute(_SELECT, (source_type, source_id)).fetchone()
        if row is None:
            return None
        url, title, org, posted, body, atts, fetched, content_hash = row[1:9]
        notice = RawNotice(source_type=source_type, source_id=source_id, url=url or "",
                           title=title, department=org or "", posted_at=posted, body_text=body,
                           attachments=_attachments_from_json(atts), fetched_at=fetched)
        notice.content_hash = content_hash  # 저장된 값이 기준
        return notice

    def known_ids(self, source_type: str) -> set[str]:
        rows = self.conn.execute("SELECT source_id FROM notices WHERE source = %s",
                                 (source_type,)).fetchall()
        return {r[0] for r in rows}

    def touch(self, source_type: str, source_id: str, checked_at: datetime) -> None:
        self.conn.execute("UPDATE notices SET fetched_at = %s WHERE source = %s AND source_id = %s",
                          (checked_at, source_type, source_id))

    def save(self, notice: RawNotice, *, change: ChangeStatus, notice_type: str,
             first_seen_at: datetime | None = None, only_if_newer: bool = False) -> str:
        """upsert. DB의 현재 행을 기준으로 규칙을 적용하고 실제로 일어난 변경(new/changed/
        unchanged, `only_if_newer`에서 낡은 파일이면 skipped)을 돌려준다 (`change`는 호출자의
        판단일 뿐 DB 상태가 우선)."""
        fetched = notice.fetched_at or datetime.now(UTC)
        reason = hide_reason(notice, notice_type)
        common = (notice.url or None, notice.title, notice.department or None,
                  _posted_at(notice.posted_at))
        body = (notice.body_text, Jsonb(_attachments_json(notice.attachments)),
                notice.content_hash)
        key = (notice.source_type, notice.source_id)
        with self.conn.transaction():
            row = self.conn.execute(_SELECT + " FOR UPDATE OF n", key).fetchone()
            if row is None:
                cur = self.conn.execute(_INSERT, (
                    *key, *common, notice_type, *body, "hidden" if reason else "collected",
                    reason, fetched, first_seen_at))
                if cur.rowcount == 1:
                    return "new"
                row = self.conn.execute(_SELECT + " FOR UPDATE OF n", key).fetchone()
            (row_id, old_fetched, old_hash, record_id, structured_by, old_status,
             old_reason) = row[0], row[7], row[8], row[9], row[10], row[11], row[12]
            if only_if_newer and old_fetched is not None and (
                    notice.fetched_at is None or notice.fetched_at <= old_fetched):
                return "unchanged" if old_hash == notice.content_hash else "skipped"
            if old_hash == notice.content_hash:
                self.touch(*key, fetched)
                return "unchanged"
            needs_review = False
            if reason and (record_id is not None or old_status != "hidden"
                           or old_reason in COLLECTOR_REASONS):
                status = "hidden"
            elif record_id is not None:
                if structured_by == "admin":
                    status, reason, needs_review = None, old_reason, True  # 상태·사유 그대로
                else:
                    status = "collected"
            elif old_status == "hidden" and old_reason not in COLLECTOR_REASONS:
                status, reason = None, old_reason  # 관리자가 숨긴 글 — 그대로 둔다
            else:
                status = "collected"
            self.conn.execute(_UPDATE, (*common, notice_type, *body, fetched, status, reason,
                                        needs_review, row_id))
            return "changed"

    def record_run(self, run: dict) -> None:
        """실행 기록은 워커가 `collection_runs`에 쓴다 — CLI 직접 실행은 기록을 남기지 않는다."""
        log.info("DB 저장소는 실행 기록을 쓰지 않는다 (워커가 collection_runs에 기록)")


# ---------- 파일 저장분 → DB ----------

def _load_file(path: pathlib.Path) -> tuple[RawNotice, str, datetime | None]:
    record = json.loads(path.read_text(encoding="utf-8"))
    notice = RawNotice.from_dict(record["notice"])
    notice.strip_nul()
    checked = record.get("last_checked_at") or record["notice"].get("fetched_at")
    notice.fetched_at = datetime.fromisoformat(checked) if checked else None
    first = record.get("first_collected_at")
    notice_type = record.get("notice_type") or notice.notice_type or "other"
    return notice, notice_type, datetime.fromisoformat(first) if first else None


def import_files(source_dir: pathlib.Path, store: DbNoticeStore, *,
                 progress=print) -> dict[str, int]:
    """`FileNoticeStore`가 만든 `<폴더>/<source_id>.json`들을 DB로 upsert. 가져오는 폴더 안의
    `runs/`는 건너뛴다 (폴더 바깥 경로의 이름은 보지 않는다).

    - 파일의 `fetched_at`이 DB 행보다 새로울 때만 갱신한다 (낡은 파일이 새 데이터를 덮지 않는다).
    - 같은 `(source, source_id)`가 여러 파일에 있으면 `fetched_at`이 가장 새로운 하나만 쓰고 나머지는
      skipped (같으면 경로 순서가 아닌 경로 문자열이 큰 쪽 — 입력 순서와 무관하게 결정적).
    같은 폴더를 다시 가져와도 결과는 같다 (해시가 같으면 unchanged)."""
    counts = {"new": 0, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    root = pathlib.Path(source_dir)
    paths = sorted(p for p in root.rglob("*.json") if "runs" not in p.relative_to(root).parts)
    best: dict[tuple[str, str], tuple[tuple, pathlib.Path, RawNotice, str, datetime | None]] = {}
    for path in paths:
        try:
            notice, notice_type, first = _load_file(path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            counts["failed"] += 1
            progress(f"[failed] {path} — {type(e).__name__}: {e}")
            continue
        order = (notice.fetched_at.timestamp() if notice.fetched_at else float("-inf"), str(path))
        key = (notice.source_type, notice.source_id)
        if key in best and best[key][0] >= order:
            counts["skipped"] += 1
            progress(f"[skipped] {path} — 같은 글의 더 새 파일이 있다")
            continue
        if key in best:
            counts["skipped"] += 1
            progress(f"[skipped] {best[key][1]} — 같은 글의 더 새 파일이 있다")
        best[key] = (order, path, notice, notice_type, first)
    for _, path, notice, notice_type, first in (best[k] for k in sorted(best)):
        try:
            actual = store.save(notice, change=detect_change(
                store.get(notice.source_type, notice.source_id), notice),
                notice_type=notice_type, first_seen_at=first, only_if_newer=True)
        except (ValueError, TypeError, psycopg.DataError) as e:
            counts["failed"] += 1
            progress(f"[failed] {path} — {type(e).__name__}: {e}")
            continue
        counts[actual] += 1
        progress(f"[{actual}] {notice.source_type}/{notice.source_id} {notice.title}")
    return counts
