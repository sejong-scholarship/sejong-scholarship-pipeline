"""자동 실행 시각: 슬롯 계산 · 요청 넣기 · 중복 방지 · 밀린 슬롯 1개 · 실행 중이면 건너뜀."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from conftest import add_run
from psycopg.types.json import Jsonb

from sejong_pipeline.worker.schedule import enqueue_due_schedules, latest_slot

SEOUL = ZoneInfo("Asia/Seoul")


def kst(*args) -> datetime:
    return datetime(*args, tzinfo=SEOUL)


def add_schedule(conn, *, source="fake_board", enabled=True, times=("07:00", "19:00"),
                 options=None, last=None):
    conn.execute(
        "INSERT INTO collection_schedules (source, enabled, times, options, last_enqueued_at, "
        "updated_at) VALUES (%s, %s, %s, %s, %s, now())",
        (source, enabled, list(times), Jsonb(options or {"maxPages": 1, "onlyNew": True}), last))


def runs(conn) -> list[tuple]:
    return conn.execute("SELECT source, trigger, status, options FROM collection_runs "
                        "ORDER BY requested_at").fetchall()


def last_enqueued(conn, source="fake_board"):
    return conn.execute("SELECT last_enqueued_at FROM collection_schedules WHERE source = %s",
                        (source,)).fetchone()[0]


# ---------- 슬롯 계산 ----------

def test_latest_slot_today_and_yesterday():
    times = ["07:00", "19:00"]
    assert latest_slot(times, kst(2026, 12, 17, 7, 0)) == kst(2026, 12, 17, 7, 0)
    assert latest_slot(times, kst(2026, 12, 17, 12, 0)) == kst(2026, 12, 17, 7, 0)
    assert latest_slot(times, kst(2026, 12, 17, 23, 59)) == kst(2026, 12, 17, 19, 0)
    # 오늘 첫 슬롯 전 → 어제 마지막 슬롯
    assert latest_slot(times, kst(2026, 12, 17, 6, 59)) == kst(2026, 12, 16, 19, 0)


def test_latest_slot_uses_seoul_time_from_utc_clock():
    now = datetime(2026, 12, 16, 22, 30, tzinfo=UTC)  # = 12-17 07:30 KST
    assert latest_slot(["07:00"], now) == kst(2026, 12, 17, 7, 0)


def test_latest_slot_ignores_invalid_times():
    assert latest_slot(["25:00", "ab", "7:00"], kst(2026, 12, 17, 8, 0)) is None
    assert latest_slot([], kst(2026, 12, 17, 8, 0)) is None


# ---------- 요청 넣기 ----------

def test_enqueues_once_per_slot(conn):
    add_schedule(conn, options={"maxPages": 2})
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 30))
    assert [o.action for o in out] == ["enqueued"]
    assert runs(conn) == [("fake_board", "schedule", "queued", {"maxPages": 2})]
    assert last_enqueued(conn) == kst(2026, 12, 17, 7, 0)

    # 같은 슬롯을 30초 뒤 다시 확인해도 넣지 않는다
    assert enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 1)) == []
    assert len(runs(conn)) == 1


def test_next_slot_enqueues_again_after_previous_finished(conn):
    add_schedule(conn, last=kst(2026, 12, 17, 7, 0))
    conn.execute("INSERT INTO collection_runs (source, trigger, status) "
                 "VALUES ('fake_board', 'schedule', 'succeeded')")
    assert enqueue_due_schedules(conn, kst(2026, 12, 17, 18, 59)) == []
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 19, 0, 10))
    assert [o.action for o in out] == ["enqueued"]
    assert last_enqueued(conn) == kst(2026, 12, 17, 19, 0)


def test_worker_off_for_days_enqueues_only_latest_slot(conn):
    add_schedule(conn, last=kst(2026, 12, 14, 7, 0))
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 12, 0))
    assert [o.action for o in out] == ["enqueued"]
    assert len(runs(conn)) == 1
    assert last_enqueued(conn) == kst(2026, 12, 17, 7, 0)


def test_skips_slot_when_run_in_progress_but_marks_it(conn):
    add_schedule(conn)
    add_run(conn, status="running", trigger="manual")
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 5))
    assert [o.action for o in out] == ["skipped_busy"]
    assert len(runs(conn)) == 1  # 실행 중인 1건만
    assert last_enqueued(conn) == kst(2026, 12, 17, 7, 0)
    # 실행이 끝난 뒤에도 그 슬롯은 다시 넣지 않는다 (밀린 실행을 쌓지 않음)
    conn.execute("UPDATE collection_runs SET status = 'succeeded'")
    assert enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 5)) == []


def test_skips_slot_when_queued_exists(conn):
    add_schedule(conn)
    add_run(conn)
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 5))
    assert [o.action for o in out] == ["skipped_busy"]


def test_other_source_run_does_not_block(conn):
    add_schedule(conn)
    add_run(conn, source="other_board", status="running")
    out = enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 5))
    assert [o.action for o in out] == ["enqueued"]


def test_disabled_schedule_does_nothing(conn):
    add_schedule(conn, enabled=False)
    assert enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 5)) == []
    assert runs(conn) == [] and last_enqueued(conn) is None


def test_unique_index_race_counts_as_skipped(conn, connect):
    """busy 확인 직후 BE가 같은 source 요청을 넣으면(부분 고유 인덱스 위반) 건너뜀으로 처리."""
    import threading
    import time

    add_schedule(conn)
    be = connect(autocommit=False)
    be.execute("INSERT INTO collection_runs (source, trigger) VALUES ('fake_board', 'manual')")
    # BE 트랜잭션이 아직 커밋 전 → 스케줄러의 busy 확인에는 안 보이고, INSERT는 인덱스에서 기다린다
    out = []
    t = threading.Thread(target=lambda: out.extend(
        enqueue_due_schedules(conn, kst(2026, 12, 17, 7, 0, 5))))
    t.start()
    time.sleep(0.5)
    be.commit()
    t.join(timeout=10)
    assert not t.is_alive()
    assert [o.action for o in out] == ["skipped_busy"]
    assert conn.execute("SELECT trigger FROM collection_runs").fetchall() == [("manual",)]
    assert last_enqueued(conn) == kst(2026, 12, 17, 7, 0)
