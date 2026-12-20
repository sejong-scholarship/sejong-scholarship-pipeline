"""구조화 워커 루프 (ADR-012): 임시 DB · LLM_MOCK/가짜 클라이언트 (실제 API 없음)."""

import threading
import time

import psycopg
from conftest import (
    add_notice,
    add_structuring_run,
    get_structuring_run,
    run_log_rows,
)

from sejong_pipeline.structuring.mock import MockClient
from sejong_pipeline.worker import structuring_db as sdb
from sejong_pipeline.worker.structuring import (
    COUNT_KEYS,
    MSG_BATCH_NO_CANCEL,
    MSG_COST_CHANGED,
    MSG_MOCK_CHANGED,
    MSG_NO_KEY,
    StructuringWorker,
)

MOCK_ENV = {"LLM_MOCK": "true"}
RESULT_KEYS = {"counts", "failedReasons", "usage", "costUsd", "batchId", "quotesTotal",
               "quotesFailed", "unparsedMoved", "mock", "cancelled"}


def make_worker(conn, tmp_path, env=None, **kw):
    kw.setdefault("batch_poll_seconds", 0)
    kw.setdefault("sleep", lambda s: None)
    return StructuringWorker(conn, wid="pc-1", env=MOCK_ENV if env is None else env,
                             stop=kw.pop("stop", lambda: False), data_dir=tmp_path, **kw)


def messages(conn, run_id):
    return [r[2] for r in run_log_rows(conn, "structuring", run_id)]


def approve(conn, run_id):
    conn.execute("UPDATE structuring_runs SET status = 'queued' WHERE id = %s", (run_id,))


# ---------- estimating ----------

def test_estimating_writes_estimate_and_awaits_approval(conn, tmp_path):
    for i in (1, 2):
        add_notice(conn, i)
    run_id = add_structuring_run(conn, options={"limit": 10, "batch": True})
    w = make_worker(conn, tmp_path)
    assert w.step() is True
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "awaiting_approval" and row["estimated_at"] is not None
    est = row["estimate"]
    assert set(est) == {"targets", "excluded", "mode", "model", "inputTokens", "outputTokens",
                        "estCostUsd", "worstCostUsd", "limitUsd", "allowed", "mock"}
    assert est["targets"] == 2 and est["mode"] == "batch" and est["mock"] is True
    assert est["model"] == "claude-haiku-5-5" and est["limitUsd"] == 2.0 and est["allowed"] is True
    assert est["worstCostUsd"] > est["estCostUsd"] > 0
    assert row["worker_id"] == "pc-1" and row["heartbeat_at"] is not None
    assert any(m.startswith("대상 2건") for m in messages(conn, run_id))
    assert w.step() is False  # 승인 전에는 더 할 일이 없다


def test_zero_targets_succeeds_immediately(conn, tmp_path):
    run_id = add_structuring_run(conn)
    make_worker(conn, tmp_path).step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "succeeded" and row["finished_at"] is not None
    assert row["estimate"]["targets"] == 0 and row["estimate"]["allowed"] is False
    assert set(row["result"]) == RESULT_KEYS and set(row["result"]["counts"]) == set(COUNT_KEYS)
    assert messages(conn, run_id)[-1] == "구조화할 공고가 없음"


def test_missing_key_without_mock_is_not_allowed_and_logged(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn)
    make_worker(conn, tmp_path, env={}).step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "awaiting_approval" and row["estimate"]["allowed"] is False
    assert row["estimate"]["mock"] is False
    rows = run_log_rows(conn, "structuring", run_id)
    assert any(r[1] == "error" and r[2] == MSG_NO_KEY for r in rows)


def test_limit_env_makes_estimate_not_allowed(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn)
    env = {"ANTHROPIC_API_KEY": "sk-ant-fake-key-123456", "STRUCTURING_MAX_COST_USD": "0.0001"}
    make_worker(conn, tmp_path, env=env).step()
    est = get_structuring_run(conn, run_id)["estimate"]
    assert est["limitUsd"] == 0.0001 and est["allowed"] is False and est["mock"] is False


def test_bad_options_fail_estimating(conn, tmp_path):
    run_id = add_structuring_run(conn, options={"limit": 99999})
    make_worker(conn, tmp_path).step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "failed" and "limit" in row["error"]


# ---------- queued → running ----------

def estimate_and_approve(conn, w, run_id):
    w.step()
    assert get_structuring_run(conn, run_id)["status"] == "awaiting_approval"
    approve(conn, run_id)


def test_approved_sync_run_with_mock_produces_result(conn, tmp_path):
    ids = [add_notice(conn, i) for i in (1, 2, 3)]
    run_id = add_structuring_run(conn, options={"limit": 10})
    w = make_worker(conn, tmp_path)
    estimate_and_approve(conn, w, run_id)
    assert w.step() is True
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "succeeded" and row["error"] is None
    assert row["started_at"] is not None and row["finished_at"] is not None
    result = row["result"]
    assert set(result) == RESULT_KEYS and set(result["counts"]) == set(COUNT_KEYS)
    assert result["counts"]["structured"] == 3 and result["mock"] is True
    assert result["cancelled"] is False and result["batchId"] is None
    assert result["usage"]["input"] > 0 and result["costUsd"] == 0
    assert row["progress"]["processed"] == 3 and row["progress"]["total"] == 3
    # mock 결과는 DB에 쓰지 않는다 (집계·로그만)
    statuses = {r[0] for r in conn.execute(
        "SELECT status::text FROM notices WHERE id = ANY(%s::uuid[])", (ids,)).fetchall()}
    assert statuses == {"collected"}
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM notices WHERE current_record_id IS NOT NULL"
                        ).fetchone()[0] == 0
    msgs = messages(conn, run_id)
    assert sum(m.startswith("[mock] sejong_board/sejong_board-") for m in msgs) == 3
    assert msgs[-1].startswith("끝: 게시 0")
    seqs = [r[0] for r in run_log_rows(conn, "structuring", run_id)]
    assert seqs == list(range(1, len(seqs) + 1))  # 계산 때 쓴 줄에 이어 쓴다


def test_approved_batch_run_with_mock(conn, tmp_path):
    for i in (1, 2):
        add_notice(conn, i)
    run_id = add_structuring_run(conn, options={"limit": 10, "batch": True})
    w = make_worker(conn, tmp_path)
    estimate_and_approve(conn, w, run_id)
    w.step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "succeeded"
    assert row["result"]["batchId"].startswith("msgbatch_mock_")
    assert row["result"]["counts"]["structured"] == 2
    assert row["progress"]["batchId"] == row["result"]["batchId"]
    assert any(m.startswith("배치 제출: msgbatch_mock_") for m in messages(conn, run_id))


def test_reestimate_over_cap_fails(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn)
    env = {"ANTHROPIC_API_KEY": "sk-ant-fake-key-123456"}  # mock 아님 → 실제 비용 비교
    factory_calls = []

    def factory(env, state_dir):
        factory_calls.append(1)
        return MockClient()

    w = make_worker(conn, tmp_path, env=env, client_factory=factory)
    estimate_and_approve(conn, w, run_id)
    for i in range(2, 8):  # 승인 뒤 대상이 늘어 최악 비용이 승인값의 1.1배를 넘는다
        add_notice(conn, i)
    w.step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "failed" and row["error"] == MSG_COST_CHANGED
    assert factory_calls == []  # 클라이언트도 만들지 않았다
    assert conn.execute("SELECT count(*) FROM notices WHERE status = 'collected'"
                        ).fetchone()[0] == 7


def test_run_without_key_and_not_mock_fails_without_client(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn, status="queued",
                                 estimate={"worstCostUsd": 1.0}, options={"limit": 5})
    make_worker(conn, tmp_path, env={}).step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "failed" and row["error"] == MSG_NO_KEY


def test_mock_estimate_is_not_run_with_real_api(conn, tmp_path):
    """LLM_MOCK으로 계산·승인한 실행을 워커가 실제 키로 다시 떠서 가져가면 API를 부르지 않고 실패."""
    ids = [add_notice(conn, i) for i in (1, 2)]
    run_id = add_structuring_run(conn, options={"limit": 5})
    estimate_and_approve(conn, make_worker(conn, tmp_path), run_id)
    assert get_structuring_run(conn, run_id)["estimate"]["mock"] is True
    factory_calls = []

    def factory(env, state_dir):
        factory_calls.append(1)
        return MockClient()

    real = make_worker(conn, tmp_path, env={"ANTHROPIC_API_KEY": "sk-ant-fake-key-123456"},
                       client_factory=factory)
    assert real.step() is True
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "failed" and row["error"] == MSG_MOCK_CHANGED
    assert factory_calls == []
    assert {r[0] for r in conn.execute("SELECT status::text FROM notices WHERE id = ANY(%s::uuid[])",
                                       (ids,)).fetchall()} == {"collected"}


def test_real_estimate_is_not_run_in_mock(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn, status="queued", options={"limit": 5},
                                 estimate={"worstCostUsd": 1.0, "mock": False, "allowed": True})
    make_worker(conn, tmp_path).step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "failed" and row["error"] == MSG_MOCK_CHANGED


def test_failed_notices_are_logged_as_warn(conn, tmp_path):
    """실패 공고 줄은 warn — 관리자 화면에서 색으로 구분된다. 게시된 공고는 info."""
    add_notice(conn, 1)
    bad_id = add_notice(conn, 2)
    run_id = add_structuring_run(conn, status="queued", options={"limit": 5},
                                 estimate={"worstCostUsd": 1.0, "mock": False, "allowed": True})
    w = make_worker(conn, tmp_path, env={"ANTHROPIC_API_KEY": "sk-ant-fake-key-123456"},
                    client_factory=lambda env, d: MockClient({bad_id: "truncated"}))
    assert w.step() is True
    assert get_structuring_run(conn, run_id)["status"] == "succeeded"
    rows = run_log_rows(conn, "structuring", run_id)
    failed = [r for r in rows if r[2].startswith("[failed")]
    others = [r for r in rows if r[2].startswith("[") and not r[2].startswith("[failed")]
    assert len(failed) == 1 and failed[0][1] == "warn"
    assert failed[0][2].startswith("[failed:truncated] sejong_board/sejong_board-2")
    assert others and all(r[1] == "info" for r in others)


# ---------- BE 취소와 워커 claim이 겹칠 때 (BE는 조건부 UPDATE로 queued → cancelled) ----------

BE_CANCEL = ("UPDATE structuring_runs SET status = 'cancelled', finished_at = now() "
             "WHERE id = %s AND status IN ('estimating', 'awaiting_approval', 'queued')")


def test_cancel_holding_row_lock_is_skipped_by_claim(conn, connect, tmp_path):
    """BE 취소 트랜잭션이 행을 잡고 있는 순간 워커 claim은 건너뛰고, 커밋 뒤에도 가져가지 않는다."""
    run_id = add_structuring_run(conn, status="queued", estimate={"worstCostUsd": 1.0})
    be = connect(autocommit=False)
    try:
        assert be.execute(BE_CANCEL, (run_id,)).rowcount == 1  # 아직 커밋 전 (행 잠금)
        assert sdb.claim_queued(conn, "pc-1") is None
        be.commit()
    finally:
        be.close()
    assert sdb.claim_queued(conn, "pc-1") is None
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "cancelled" and row["started_at"] is None


def test_cancel_after_claim_does_not_cancel_running_row(conn, connect):
    """워커가 먼저 가져가면 BE의 queued 취소는 0행 — BE는 running으로 다시 읽어 cancel_requested를 건다."""
    run_id = add_structuring_run(conn, status="queued", estimate={"worstCostUsd": 1.0})
    worker = connect(autocommit=False)
    try:
        assert sdb.claim_queued(worker, "pc-1") is not None  # 커밋 전: 행 잠금 유지
        done = []
        be = connect()

        def cancel():
            done.append(be.execute(BE_CANCEL, (run_id,)).rowcount)

        t = threading.Thread(target=cancel)
        t.start()
        time.sleep(0.3)
        assert done == []  # 워커 트랜잭션이 끝날 때까지 기다린다
        worker.commit()
        t.join(5)
        be.close()
    finally:
        worker.close()
    assert done == [0]
    assert get_structuring_run(conn, run_id)["status"] == "running"


class FakeApiClient:
    """실제 API 대신 쓰는 가짜 (비용이 0이 아닌 usage를 낸다)."""

    model = "claude-haiku-5-5"

    def __init__(self, inner, on_call=None):
        self.inner, self.on_call, self.calls = inner, on_call, 0

    def structure(self, notice):
        self.calls += 1
        if self.on_call:
            self.on_call(self.calls)
        return self.inner.structure(notice)


def test_sync_cancel_between_notices_keeps_processed(conn, tmp_path):
    for i in (1, 2, 3):
        add_notice(conn, i)
    run_id = add_structuring_run(conn, options={"limit": 10})
    other = psycopg.connect(conn.info.dsn, autocommit=True)  # BE 역할의 별도 연결

    def cancel_after_first(n):
        if n == 1:
            other.execute("UPDATE structuring_runs SET cancel_requested = true WHERE id = %s",
                          (run_id,))

    client = FakeApiClient(MockClient(), cancel_after_first)
    w = make_worker(conn, tmp_path, client_factory=lambda e, d: client, cancel_interval=0)
    estimate_and_approve(conn, w, run_id)
    w.step()
    other.close()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "cancelled" and row["result"]["cancelled"] is True
    assert client.calls == 1 and row["result"]["counts"]["structured"] == 1
    assert conn.execute("SELECT count(*) FROM notices WHERE status = 'structured'"
                        ).fetchone()[0] == 0


class FakeBatchClient(MockClient):
    def __init__(self, on_status):
        super().__init__()
        self.on_status, self.status_calls = on_status, 0

    def batch_status(self, batch_id):
        self.status_calls += 1
        self.on_status(self.status_calls)
        return "ended" if self.status_calls >= 3 else "in_progress"


def test_batch_ignores_cancel_after_submit_and_logs_once(conn, tmp_path):
    for i in (1, 2):
        add_notice(conn, i)
    run_id = add_structuring_run(conn, options={"limit": 10, "batch": True})
    other = psycopg.connect(conn.info.dsn, autocommit=True)

    def on_status(n):
        if n == 1:
            other.execute("UPDATE structuring_runs SET cancel_requested = true WHERE id = %s",
                          (run_id,))

    client = FakeBatchClient(on_status)
    w = make_worker(conn, tmp_path, client_factory=lambda e, d: client, cancel_interval=0)
    estimate_and_approve(conn, w, run_id)
    w.step()
    other.close()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "succeeded" and row["result"]["cancelled"] is False
    assert row["result"]["counts"]["structured"] == 2
    assert messages(conn, run_id).count(MSG_BATCH_NO_CANCEL) == 1
    assert client.status_calls == 3


def test_batch_cancel_before_submit_is_allowed(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn, options={"limit": 10, "batch": True})
    w = make_worker(conn, tmp_path, cancel_interval=0)
    estimate_and_approve(conn, w, run_id)
    conn.execute("UPDATE structuring_runs SET cancel_requested = true WHERE id = %s", (run_id,))
    w.step()
    row = get_structuring_run(conn, run_id)
    assert row["status"] == "cancelled" and row["result"]["batchId"] is None


def test_heartbeat_is_refreshed_while_waiting_for_batch(conn, tmp_path):
    add_notice(conn, 1)
    run_id = add_structuring_run(conn, options={"limit": 10, "batch": True})
    beats = []
    other = psycopg.connect(conn.info.dsn, autocommit=True)

    def on_status(n):
        beats.append(other.execute("SELECT heartbeat_at FROM structuring_runs WHERE id = %s",
                                   (run_id,)).fetchone()[0])

    client = FakeBatchClient(on_status)
    w = make_worker(conn, tmp_path, client_factory=lambda e, d: client, heartbeat_interval=0,
                    batch_poll_seconds=0.05, sleep=time.sleep)
    estimate_and_approve(conn, w, run_id)
    w.step()
    other.close()
    assert len(beats) == 3 and beats[-1] > beats[0]


# ---------- 멈춘 실행 · 동시성 ----------

def test_stale_running_and_estimating_are_failed_worker_lost(conn, tmp_path):
    a = add_structuring_run(conn, status="running", worker_id="dead-1")
    conn.execute("UPDATE structuring_runs SET heartbeat_at = now() - interval '6 minutes' "
                 "WHERE id = %s", (a,))
    w = make_worker(conn, tmp_path)
    w.step()
    row = get_structuring_run(conn, a)
    assert row["status"] == "failed" and row["error"] == "worker lost"
    # 새 실행 → 워커가 잡은 estimating이 멈추면 같은 규칙
    b = add_structuring_run(conn, status="estimating", worker_id="dead-1")
    conn.execute("UPDATE structuring_runs SET heartbeat_at = now() - interval '6 minutes' "
                 "WHERE id = %s", (b,))
    w.reap(force=True)
    assert get_structuring_run(conn, b)["error"] == "worker lost"


def test_fresh_and_unclaimed_runs_are_not_reaped(conn, tmp_path):
    a = add_structuring_run(conn, status="running", worker_id="alive")
    conn.execute("UPDATE structuring_runs SET heartbeat_at = now() WHERE id = %s", (a,))
    assert sdb.reap_stale_runs(conn) == []
    conn.execute("UPDATE structuring_runs SET status = 'cancelled' WHERE id = %s", (a,))
    b = add_structuring_run(conn)  # 아직 아무 워커도 잡지 않음
    conn.execute("UPDATE structuring_runs SET requested_at = now() - interval '1 hour' "
                 "WHERE id = %s", (b,))
    assert sdb.reap_stale_runs(conn) == []


def test_single_active_index_blocks_second_run(conn):
    add_structuring_run(conn)
    try:
        add_structuring_run(conn)
    except psycopg.errors.UniqueViolation:
        return
    raise AssertionError("부분 고유 인덱스가 동작하지 않음")


def test_both_queues_run_in_separate_threads(conn, fake_source, tmp_path, database_url):
    """수집 루프(메인)와 구조화 루프(스레드)가 각자 연결로 둘 다 처리하고 로그를 남긴다."""
    import argparse

    from conftest import add_run, get_run

    from sejong_pipeline.worker import __main__ as wm

    add_notice(conn, 1)
    collection_id = add_run(conn)
    structuring_id = add_structuring_run(conn)
    seen = []
    original = StructuringWorker.estimate

    def spy(self, run):
        seen.append(threading.current_thread().name)
        return original(self, run)

    StructuringWorker.estimate = spy
    try:
        args = argparse.Namespace(poll=0.1, once=True, store="file", data_dir=tmp_path,
                                  structuring_data_dir=tmp_path)
        code = wm.run_queues(database_url, args, dict(MOCK_ENV), "pc-1", wm.StopFlag(),
                             ["collection", "structuring"])
    finally:
        StructuringWorker.estimate = original
    assert code == 0
    assert seen == ["structuring"]
    assert get_run(conn, collection_id)["status"] == "succeeded"
    assert get_structuring_run(conn, structuring_id)["status"] == "awaiting_approval"
    assert run_log_rows(conn, "collection", collection_id)
    assert run_log_rows(conn, "structuring", structuring_id)


def test_queues_option_selects_only_structuring(conn, fake_source, tmp_path, database_url):
    import argparse

    from conftest import add_run, get_run

    from sejong_pipeline.worker import __main__ as wm

    add_notice(conn, 1)
    collection_id = add_run(conn)
    structuring_id = add_structuring_run(conn)
    args = argparse.Namespace(poll=0.1, once=True, store="file", data_dir=tmp_path,
                              structuring_data_dir=tmp_path)
    assert wm.run_queues(database_url, args, dict(MOCK_ENV), "pc-1", wm.StopFlag(),
                         ["structuring"]) == 0
    assert get_run(conn, collection_id)["status"] == "queued"
    assert get_structuring_run(conn, structuring_id)["status"] == "awaiting_approval"


def test_queues_flag_rejects_unknown(capsys):
    import pytest

    from sejong_pipeline.worker import __main__ as wm

    with pytest.raises(SystemExit):
        wm.main(["--queues", "collection,bogus"])
