"""자동 실행 시각(`collection_schedules`) → `collection_runs`에 `schedule` 요청 넣기 (ADR-010).

- 시각은 Asia/Seoul 기준 `HH:MM`. 지금 이전의 **가장 최근 슬롯 1개**만 본다 — 워커가 며칠 꺼져
  있다 켜져도 밀린 슬롯을 여러 번 넣지 않는다.
- `last_enqueued_at`(마지막으로 처리한 슬롯 시각)이 그 슬롯보다 이전이면 처리한다.
- 같은 출처에 `queued`·`running`이 있으면 요청은 넣지 않고 슬롯만 처리한 것으로 표시한다.
- 요청 추가와 `last_enqueued_at` 갱신은 한 트랜잭션. 스케줄 행을 `FOR UPDATE`로 잠가 워커가
  둘이어도 같은 슬롯을 두 번 넣지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

SEOUL = ZoneInfo("Asia/Seoul")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass
class ScheduleOutcome:
    source: str
    slot: datetime
    action: str  # enqueued | skipped_busy
    run_id: object | None = None


def latest_slot(times: list[str], now: datetime) -> datetime | None:
    """`now` 이전(같은 시각 포함)의 가장 최근 슬롯 (Asia/Seoul). 형식이 틀린 시각은 무시."""
    local = now.astimezone(SEOUL)
    best: datetime | None = None
    for t in times:
        m = _HHMM.match(t or "")
        if not m:
            continue
        hm = time(int(m[1]), int(m[2]))
        for day in (local.date(), local.date() - timedelta(days=1)):
            slot = datetime.combine(day, hm, SEOUL)
            if slot <= local and (best is None or slot > best):
                best = slot
    return best


def _due(times, last: datetime | None, now: datetime) -> datetime | None:
    slot = latest_slot(list(times or []), now)
    if slot is None or (last is not None and last >= slot):
        return None
    return slot


def enqueue_due_schedules(conn: psycopg.Connection, now: datetime) -> list[ScheduleOutcome]:
    """켜진 스케줄마다 처리할 슬롯이 있으면 요청을 넣는다. 처리한 슬롯만 돌려준다."""
    outcomes = []
    rows = conn.execute("SELECT source, times, last_enqueued_at FROM collection_schedules "
                        "WHERE enabled ORDER BY source").fetchall()
    for source, times, last in rows:
        if _due(times, last, now) is None:
            continue
        with conn.transaction():
            row = conn.execute(
                "SELECT times, options, last_enqueued_at FROM collection_schedules "
                "WHERE source = %s AND enabled FOR UPDATE", (source,)).fetchone()
            if row is None:
                continue
            times, options, last = row
            slot = _due(times, last, now)
            if slot is None:  # 다른 워커가 먼저 처리
                continue
            run_id = _insert_unless_busy(conn, source, options or {})
            conn.execute("UPDATE collection_schedules SET last_enqueued_at = %s "
                         "WHERE source = %s", (slot, source))
        outcomes.append(ScheduleOutcome(source, slot, "enqueued" if run_id else "skipped_busy",
                                        run_id))
    return outcomes


def _insert_unless_busy(conn: psycopg.Connection, source: str, options: dict):
    busy = conn.execute("SELECT 1 FROM collection_runs WHERE source = %s "
                        "AND status IN ('queued', 'running') LIMIT 1", (source,)).fetchone()
    if busy:
        return None
    try:
        with conn.transaction():  # savepoint: BE의 부분 고유 인덱스와 경합하면 건너뜀으로 처리
            return conn.execute(
                "INSERT INTO collection_runs (source, trigger, options) "
                "VALUES (%s, 'schedule', %s) RETURNING id", (source, Jsonb(options))).fetchone()[0]
    except psycopg.errors.UniqueViolation:
        return None
