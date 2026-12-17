"""실행: 옵션 변환 · 첨부 AND 규칙 · 진행/heartbeat · 취소 · 실패."""

from datetime import date

import httpx
import pytest
from conftest import add_run, get_run

from sejong_pipeline.worker.db import claim_next_run
from sejong_pipeline.worker.run import RunReporter, execute_run, to_collect_options


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _execute(conn, tmp_path, *, env=None, clock=None, stop=None, **kw):
    run = claim_next_run(conn, "pc-1")
    assert run is not None
    return run, execute_run(conn, run, worker_id="pc-1", data_dir=tmp_path, env=env or {},
                            clock=clock or FakeClock(), stop_requested=stop, **kw)


# ---------- 옵션 변환 ----------

def test_options_camel_case_to_collect_options(tmp_path):
    opts = to_collect_options({"maxPages": 3, "since": "2026-01-02", "onlyNew": True},
                              env={}, data_dir=tmp_path)
    assert opts.max_pages == 3 and opts.since == date(2026, 1, 2) and opts.only_new is True
    assert opts.attachments_enabled is False and opts.dry_run is False
    assert opts.data_dir == tmp_path

    empty = to_collect_options({}, env={}, data_dir=tmp_path)
    assert empty.max_pages is None and empty.since is None and empty.only_new is False


@pytest.mark.parametrize("bad", [{"maxPages": 0}, {"maxPages": "3"}, {"maxPages": True},
                                 {"since": "2026/01/02"}, {"onlyNew": "yes"},
                                 {"attachments": 1}])
def test_options_invalid_raise(bad, tmp_path):
    with pytest.raises(ValueError):
        to_collect_options(bad, env={}, data_dir=tmp_path)


@pytest.mark.parametrize(("requested", "env_value", "expected"), [
    (True, "true", True), (True, "false", False), (True, None, False),
    (False, "true", False), (None, "true", False),
])
def test_attachments_need_request_and_worker_switch(requested, env_value, expected, conn,
                                                    fake_source, tmp_path):
    options = {} if requested is None else {"attachments": requested}
    run_id = add_run(conn, options=options)
    env = {} if env_value is None else {"SEJONG_ATTACHMENTS_ENABLED": env_value}
    _execute(conn, tmp_path, env=env)
    assert fake_source.built_with_attachments == [expected]
    assert get_run(conn, run_id)["result"]["attachments_enabled"] is expected


# ---------- 성공 · 진행 ----------

def test_success_records_result_and_progress(conn, fake_source, tmp_path):
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path)
    assert status == "succeeded"
    row = get_run(conn, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    assert row["finished_at"] is not None and row["heartbeat_at"] is not None
    assert set(row["result"]) == {"counts", "listed", "warnings", "errors",
                                  "attachments_enabled", "cancelled", "dry_run"}
    assert row["result"]["counts"] == {"new": 3, "changed": 0, "unchanged": 0,
                                       "skipped": 0, "failed": 0}
    assert row["result"]["listed"] == 3 and row["result"]["cancelled"] is False
    p = row["progress"]
    assert p["phase"] == "fetching" and p["listed"] == 3 and p["processed"] == 3
    assert "102" in p["current"]
    assert (tmp_path / "fake_board/100.json").exists()


def test_progress_written_during_run(conn, connect, fake_source, tmp_path):
    clock = FakeClock()
    seen = []
    watcher = connect()

    def on_ref(i, ref):
        clock.t += 5  # 공고 사이 5초
        seen.append(get_run(watcher, run_id)["progress"])

    fake_source.on_ref = on_ref
    run_id = add_run(conn)
    _execute(conn, tmp_path, clock=clock)
    assert seen[0]["phase"] == "listing"  # 시작 직후 기록
    assert seen[1]["processed"] == 1 and seen[2]["processed"] == 2


def test_reporter_throttles_progress_but_keeps_heartbeat(conn, fake_source, tmp_path):
    from sejong_pipeline.collect import ProgressEvent

    run_id = add_run(conn)
    run = claim_next_run(conn, "pc-1")
    clock = FakeClock()
    r = RunReporter(conn, run.id, clock=clock)
    r.on_event(ProgressEvent("start", "시작"))
    assert r.writes == 1
    for i in range(5):  # 2초 안에 몰린 이벤트는 묶는다
        clock.t += 0.3
        r.on_event(ProgressEvent("notice", f"[new] {i}", str(i), "new"))
    assert r.writes == 1
    clock.t += 1.0  # 마지막 쓰기 뒤 2.5초 — 다음 확인 때 밀린 진행을 쓴다
    r.tick()
    assert r.writes == 2
    assert get_run(conn, run_id)["progress"]["processed"] == 5

    r.tick()  # 바뀐 게 없으면 쓰지 않는다
    assert r.writes == 2
    clock.t += 15  # 진행이 없어도 heartbeat는 30초를 넘기지 않게
    before = get_run(conn, run_id)["heartbeat_at"]
    r.tick()
    assert r.writes == 3
    assert get_run(conn, run_id)["heartbeat_at"] >= before


# ---------- 취소 ----------

def test_cancel_requested_finishes_cancelled(conn, connect, fake_source, tmp_path):
    admin = connect()
    clock = FakeClock()

    def on_ref(i, ref):
        clock.t += 1.5
        if i == 1:
            admin.execute("UPDATE collection_runs SET cancel_requested = true WHERE id = %s",
                          (run_id,))

    fake_source.on_ref = on_ref
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path, clock=clock)
    assert status == "cancelled"
    row = get_run(conn, run_id)
    assert row["status"] == "cancelled" and row["result"]["cancelled"] is True
    assert row["result"]["counts"]["new"] == 1  # 두 번째 공고 전에 멈춤
    assert row["error"] is None and row["finished_at"] is not None


def test_cancel_check_at_most_once_per_second(conn, fake_source, tmp_path):
    add_run(conn)
    run = claim_next_run(conn, "pc-1")
    clock = FakeClock()
    r = RunReporter(conn, run.id, clock=clock)
    for _ in range(10):
        r.should_cancel()
    assert r.cancel_checks == 1
    clock.t += 1.0
    r.should_cancel()
    assert r.cancel_checks == 2


def test_local_stop_finishes_cancelled_with_note(conn, fake_source, tmp_path):
    stop = {"now": False}
    fake_source.on_ref = lambda i, ref: stop.update(now=i == 1)
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path, stop=lambda: stop["now"])
    assert status == "cancelled"
    row = get_run(conn, run_id)
    assert row["status"] == "cancelled" and "워커 종료" in row["error"]


# ---------- 실패 ----------

def test_exception_marks_failed_with_one_line_error(conn, fake_source, tmp_path):
    fake_source.list_error = RuntimeError("파싱 실패\n두 번째 줄")
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path)
    assert status == "failed"
    row = get_run(conn, run_id)
    assert row["status"] == "failed" and row["finished_at"] is not None
    assert row["error"] == "RuntimeError: 파싱 실패 두 번째 줄"
    assert row["result"] is None


def test_listing_failure_marks_failed_with_result(conn, fake_source, tmp_path):
    fake_source.list_error = httpx.ConnectError("연결 거부")
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path)
    assert status == "failed"
    row = get_run(conn, run_id)
    assert "목록 요청 실패" in row["error"]
    assert row["result"]["errors"][0]["source_id"] is None


def test_notice_failures_still_succeed(conn, fake_source, tmp_path):
    def broken(ref):
        raise ValueError("본문 없음")

    fake_source.fetch_notice = broken
    run_id = add_run(conn)
    _, status = _execute(conn, tmp_path)
    assert status == "succeeded"
    assert get_run(conn, run_id)["result"]["counts"]["failed"] == 3


def test_unknown_source_and_bad_options_fail(conn, fake_source, tmp_path):
    unknown = add_run(conn, source="nowhere_board")
    _execute(conn, tmp_path)
    assert get_run(conn, unknown)["status"] == "failed"
    assert "알 수 없는 출처" in get_run(conn, unknown)["error"]

    bad = add_run(conn, options={"maxPages": 0})
    _execute(conn, tmp_path)
    assert get_run(conn, bad)["status"] == "failed"
    assert "maxPages" in get_run(conn, bad)["error"]
