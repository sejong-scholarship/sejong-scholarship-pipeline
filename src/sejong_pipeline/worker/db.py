"""`collection_runs` 읽기·쓰기 (ADR-010). 테이블은 BE Prisma 마이그레이션이 만든다 (ADR-004).

여기서는 DDL을 실행하지 않고, SQL 값은 모두 파라미터 바인딩으로 넘긴다.
연결은 autocommit으로 연다 — 문장 하나가 곧 트랜잭션이고, 여러 문장이 묶여야 하는 곳
(스케줄)만 `conn.transaction()`을 쓴다.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import psycopg
from psycopg.types.json import Jsonb

STALE_AFTER = timedelta(minutes=5)
WORKER_LOST = "worker lost"
FINAL_STATUSES = ("succeeded", "failed", "cancelled")


@dataclass
class Run:
    id: uuid.UUID
    source: str
    trigger: str
    options: dict = field(default_factory=dict)
    requested_by: str | None = None
    requested_at: datetime | None = None


_CLAIM = """
UPDATE collection_runs
   SET status = 'running', started_at = now(), heartbeat_at = now(), worker_id = %s
 WHERE id = (SELECT id FROM collection_runs
              WHERE status = 'queued'
              ORDER BY requested_at
              FOR UPDATE SKIP LOCKED
              LIMIT 1)
RETURNING id, source, trigger, options, requested_by, requested_at
"""


def claim_next_run(conn: psycopg.Connection, worker_id: str) -> Run | None:
    """가장 오래된 `queued` 1건을 `running`으로 바꿔 가져간다. 다른 워커가 잡은 행은 건너뛴다."""
    row = conn.execute(_CLAIM, (worker_id,)).fetchone()
    if row is None:
        return None
    run_id, source, trigger, options, requested_by, requested_at = row
    return Run(run_id, source, str(trigger), options or {}, requested_by, requested_at)


def reap_stale_runs(conn: psycopg.Connection, older_than: timedelta = STALE_AFTER) -> list:
    """`running`인데 heartbeat가 `older_than` 넘게 없는 행을 `failed`(`worker lost`)로 정리."""
    rows = conn.execute(
        "UPDATE collection_runs SET status = 'failed', error = %s, finished_at = now() "
        "WHERE status = 'running' "
        "AND coalesce(heartbeat_at, started_at, requested_at) < now() - %s "
        "RETURNING id",
        (WORKER_LOST, older_than)).fetchall()
    return [r[0] for r in rows]


def write_progress(conn: psycopg.Connection, run_id, progress: dict | None) -> None:
    """진행 상황과 heartbeat를 함께 갱신. `progress`가 None이면 heartbeat만."""
    if progress is None:
        conn.execute("UPDATE collection_runs SET heartbeat_at = now() "
                     "WHERE id = %s AND status = 'running'", (run_id,))
    else:
        conn.execute("UPDATE collection_runs SET progress = %s, heartbeat_at = now() "
                     "WHERE id = %s AND status = 'running'", (Jsonb(progress), run_id))


def read_cancel(conn: psycopg.Connection, run_id) -> bool:
    """취소 요청이 있거나, 행이 더는 `running`이 아니면(다른 워커가 정리 등) 참."""
    row = conn.execute("SELECT cancel_requested, status FROM collection_runs WHERE id = %s",
                       (run_id,)).fetchone()
    return row is None or bool(row[0]) or str(row[1]) != "running"


def finish_run(conn: psycopg.Connection, run_id, *, worker_id: str, status: str,
               result: dict | None, error: str | None, progress: dict | None) -> bool:
    """실행을 끝낸다. 이 워커가 잡은 `running` 행만 바꾼다 — 바꿨으면 참."""
    if status not in FINAL_STATUSES:
        raise ValueError(f"끝난 상태가 아님: {status}")
    cur = conn.execute(
        "UPDATE collection_runs SET status = %s, finished_at = now(), heartbeat_at = now(), "
        "result = %s, error = %s, progress = coalesce(%s, progress) "
        "WHERE id = %s AND status = 'running' AND worker_id = %s",
        (status, None if result is None else Jsonb(result), error,
         None if progress is None else Jsonb(progress), run_id, worker_id))
    return cur.rowcount == 1


def tables_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass('collection_runs') IS NOT NULL "
                       "AND to_regclass('collection_schedules') IS NOT NULL").fetchone()
    return bool(row[0])
