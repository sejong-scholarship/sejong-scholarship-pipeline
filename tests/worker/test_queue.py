"""대기열: 가져가기(claim) · 동시 워커 · 멈춘 실행 정리."""

import psycopg
import pytest
from conftest import add_run, get_run

from sejong_pipeline.worker.db import claim_next_run, reap_stale_runs


def test_claim_takes_oldest_queued_and_marks_running(conn):
    # 같은 source에 queued·running은 1개뿐(BE 부분 고유 인덱스)이라 출처를 나눈다
    newer = add_run(conn, source="b_board", options={"maxPages": 2})
    older = add_run(conn, source="a_board", requested_at_offset="-1 minute",
                    options={"onlyNew": True})
    add_run(conn, status="succeeded", requested_at_offset="-1 hour")

    run = claim_next_run(conn, "pc-1")
    assert run is not None and run.id == older
    assert run.source == "a_board" and run.trigger == "manual"
    assert run.options == {"onlyNew": True}
    row = get_run(conn, older)
    assert row["status"] == "running" and row["worker_id"] == "pc-1"
    assert row["started_at"] is not None and row["heartbeat_at"] is not None

    assert claim_next_run(conn, "pc-1").id == newer
    assert claim_next_run(conn, "pc-1") is None


def test_claim_returns_none_without_queued(conn):
    add_run(conn, status="cancelled")
    add_run(conn, status="running")
    assert claim_next_run(conn, "pc-1") is None


def test_two_workers_cannot_take_same_row(conn, connect):
    only = add_run(conn)
    a, b = connect(), connect()
    with a.transaction():  # a가 가져가고 아직 커밋하지 않은 상태
        got_a = claim_next_run(a, "pc-a")
        got_b = claim_next_run(b, "pc-b")  # 잠긴 행은 건너뛴다 (기다리지 않음)
    assert got_a.id == only and got_b is None
    assert claim_next_run(b, "pc-b") is None  # 커밋 뒤에도 이미 running
    assert get_run(conn, only)["worker_id"] == "pc-a"


def test_two_workers_take_different_rows(conn, connect):
    first = add_run(conn, source="a_board", requested_at_offset="-1 minute")
    second = add_run(conn, source="b_board")
    a, b = connect(), connect()
    with a.transaction():
        got_a = claim_next_run(a, "pc-a")
        got_b = claim_next_run(b, "pc-b")
    assert {got_a.id, got_b.id} == {first, second}


def test_reap_stale_running_rows(conn):
    stale = add_run(conn, status="running", worker_id="old")
    conn.execute("UPDATE collection_runs SET started_at = now() - interval '1 hour', "
                 "heartbeat_at = now() - interval '6 minutes' WHERE id = %s", (stale,))
    fresh = add_run(conn, source="b_board", status="running", worker_id="alive")
    conn.execute("UPDATE collection_runs SET started_at = now(), heartbeat_at = now() - "
                 "interval '4 minutes' WHERE id = %s", (fresh,))
    queued = add_run(conn, source="c_board", requested_at_offset="-1 day")

    assert reap_stale_runs(conn) == [stale]
    row = get_run(conn, stale)
    assert row["status"] == "failed" and row["error"] == "worker lost"
    assert row["finished_at"] is not None
    assert get_run(conn, fresh)["status"] == "running"
    assert get_run(conn, queued)["status"] == "queued"
    assert reap_stale_runs(conn) == []


def test_reap_running_without_heartbeat_uses_started_at(conn):
    stale = add_run(conn, status="running")
    conn.execute("UPDATE collection_runs SET started_at = now() - interval '10 minutes' "
                 "WHERE id = %s", (stale,))
    assert reap_stale_runs(conn) == [stale]


def test_ddl_copy_has_be_partial_unique_index(conn):
    add_run(conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        add_run(conn, status="running")
