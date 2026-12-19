"""`structuring_runs` 읽기·쓰기 (ADR-012). 테이블은 BE Prisma 마이그레이션이 만든다 (ADR-004).

DDL 없음, SQL 값은 모두 바인딩. 연결은 autocommit (문장 하나가 트랜잭션).
상태를 바꾸는 UPDATE는 항상 `status`(와 워커 ID)를 조건으로 건다 — BE가 같은 행을 취소로 바꿨다면
워커의 쓰기는 0행이 되고, 호출자는 그걸 "이미 끝남"으로 본다.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg
from psycopg.types.json import Jsonb

from sejong_pipeline.worker.db import FINAL_STATUSES, STALE_AFTER, WORKER_LOST

ACTIVE_WORKER_STATUSES = ("estimating", "running")


@dataclass
class StructuringRun:
    id: uuid.UUID
    options: dict = field(default_factory=dict)
    estimate: dict | None = None
    requested_by: str | None = None


def tables_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass('structuring_runs') IS NOT NULL "
                       "AND to_regclass('run_logs') IS NOT NULL").fetchone()
    return bool(row[0])


def _to_run(row) -> StructuringRun | None:
    if row is None:
        return None
    return StructuringRun(row[0], row[1] or {}, row[2], row[3])


def claim_estimating(conn: psycopg.Connection, worker_id: str) -> StructuringRun | None:
    """아직 아무 워커도 잡지 않은 `estimating` 1건을 잡는다 (`worker_id`·heartbeat 기록)."""
    row = conn.execute(
        "UPDATE structuring_runs SET worker_id = %s, heartbeat_at = now(), "
        "progress = %s "
        "WHERE id = (SELECT id FROM structuring_runs WHERE status = 'estimating' "
        "             AND worker_id IS NULL ORDER BY requested_at FOR UPDATE SKIP LOCKED LIMIT 1) "
        "RETURNING id, options, estimate, requested_by",
        (worker_id, Jsonb({"phase": "estimating", "processed": 0, "total": 0}))).fetchone()
    return _to_run(row)


def claim_queued(conn: psycopg.Connection, worker_id: str) -> StructuringRun | None:
    """승인된 `queued` 1건을 `running`으로 바꿔 가져간다."""
    row = conn.execute(
        "UPDATE structuring_runs SET status = 'running', started_at = now(), heartbeat_at = now(), "
        "worker_id = %s, progress = %s "
        "WHERE id = (SELECT id FROM structuring_runs WHERE status = 'queued' "
        "             ORDER BY requested_at FOR UPDATE SKIP LOCKED LIMIT 1) "
        "RETURNING id, options, estimate, requested_by",
        (worker_id, Jsonb({"phase": "estimating", "processed": 0, "total": 0}))).fetchone()
    return _to_run(row)


def write_estimate(conn: psycopg.Connection, run_id, worker_id: str, estimate: dict, *,
                   status: str, result: dict | None = None) -> bool:
    """계산한 estimate를 쓰고 `awaiting_approval`(또는 대상 0건이면 `succeeded`)로 바꾼다."""
    if status not in ("awaiting_approval", "succeeded"):
        raise ValueError(f"estimate 뒤 상태가 아님: {status}")
    cur = conn.execute(
        "UPDATE structuring_runs SET estimate = %s, estimated_at = now(), status = %s, "
        "heartbeat_at = now(), result = %s, "
        "finished_at = CASE WHEN %s = 'succeeded' THEN now() ELSE finished_at END "
        "WHERE id = %s AND status = 'estimating' AND worker_id = %s",
        (Jsonb(estimate), status, None if result is None else Jsonb(result), status,
         run_id, worker_id))
    return cur.rowcount == 1


def write_progress(conn: psycopg.Connection, run_id, worker_id: str,
                   progress: dict | None) -> None:
    """진행 + heartbeat (`progress`가 None이면 heartbeat만)."""
    if progress is None:
        conn.execute("UPDATE structuring_runs SET heartbeat_at = now() "
                     "WHERE id = %s AND worker_id = %s AND status = 'running'",
                     (run_id, worker_id))
    else:
        conn.execute("UPDATE structuring_runs SET progress = %s, heartbeat_at = now() "
                     "WHERE id = %s AND worker_id = %s AND status = 'running'",
                     (Jsonb(progress), run_id, worker_id))


def read_cancel(conn: psycopg.Connection, run_id) -> bool:
    row = conn.execute("SELECT cancel_requested, status FROM structuring_runs WHERE id = %s",
                       (run_id,)).fetchone()
    return row is None or bool(row[0]) or str(row[1]) != "running"


def finish_run(conn: psycopg.Connection, run_id, *, worker_id: str, status: str,
               result: dict | None, error: str | None, progress: dict | None = None,
               from_status: str = "running") -> bool:
    """실행을 끝낸다 (이 워커가 잡은 `from_status` 행만). 바꿨으면 참."""
    if status not in FINAL_STATUSES:
        raise ValueError(f"끝난 상태가 아님: {status}")
    cur = conn.execute(
        "UPDATE structuring_runs SET status = %s, finished_at = now(), heartbeat_at = now(), "
        "result = %s, error = %s, progress = coalesce(%s, progress) "
        "WHERE id = %s AND status = %s AND worker_id = %s",
        (status, None if result is None else Jsonb(result), error,
         None if progress is None else Jsonb(progress), run_id, from_status, worker_id))
    return cur.rowcount == 1


def reap_stale_runs(conn: psycopg.Connection, older_than: timedelta = STALE_AFTER) -> list:
    """워커가 잡은 `estimating`·`running`인데 heartbeat가 `older_than` 넘게 없으면 `failed`(worker lost).

    아직 아무도 잡지 않은 `estimating`(워커가 꺼져 있는 중)은 건드리지 않는다 — 화면이 안내하고
    관리자가 취소한다."""
    rows = conn.execute(
        "UPDATE structuring_runs SET status = 'failed', error = %s, finished_at = now() "
        "WHERE status IN ('estimating', 'running') AND worker_id IS NOT NULL "
        "AND coalesce(heartbeat_at, started_at, requested_at) < now() - %s "
        "RETURNING id", (WORKER_LOST, older_than)).fetchall()
    return [r[0] for r in rows]
