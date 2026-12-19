"""run_logs 쓰기: 줄 길이·5,000줄 한도·비밀값 가림·수집 로그."""

from conftest import add_run, get_run, run_log_rows

from sejong_pipeline.worker.db import claim_next_run
from sejong_pipeline.worker.logs import CUTOFF_MESSAGE, RunLogWriter, redact, secret_values
from sejong_pipeline.worker.run import execute_run


def _writer(conn, run_id, **kw):
    return RunLogWriter(conn, "collection", run_id, **kw)


def test_lines_get_sequence_and_truncate_to_500(conn):
    run_id = add_run(conn)
    log = _writer(conn, run_id)
    log.info("첫 줄")
    log.warning("가" * 900)
    log.error("두\n줄")
    rows = run_log_rows(conn, "collection", run_id)
    assert [r[0] for r in rows] == [1, 2, 3]
    assert [r[1] for r in rows] == ["info", "warn", "error"]
    assert len(rows[1][2]) == 500 and rows[1][2].endswith("…")
    assert rows[2][2] == "두 줄"


def test_cap_at_5000_lines_with_cutoff_warn_and_final_slot(conn):
    run_id = add_run(conn)
    log = _writer(conn, run_id, max_lines=50)
    for i in range(200):
        log.info(f"줄 {i}")
    log.write("info", "끝 줄", final=True)
    rows = run_log_rows(conn, "collection", run_id)
    assert len(rows) == 50
    assert rows[-1][2] == "끝 줄"
    assert rows[-2][1:] == ("warn", CUTOFF_MESSAGE)
    assert [r[0] for r in rows] == list(range(1, 51))


def test_default_cap_is_5000(conn):
    run_id = add_run(conn)
    log = _writer(conn, run_id)
    for i in range(5100):
        log.info(f"줄 {i}")
    log.write("info", "끝", final=True)
    n, last = conn.execute("SELECT count(*), max(seq) FROM run_logs WHERE run_id = %s",
                           (run_id,)).fetchone()
    assert n == last == 5000


def test_secrets_are_masked():
    env = {"ANTHROPIC_API_KEY": "sk-ant-api03-SECRETVALUE",
           "DATABASE_URL": "postgresql://u:hunter2pw@h/db"}
    secrets = secret_values(env)
    text = redact("키 sk-ant-api03-SECRETVALUE 비번 hunter2pw url postgresql://u:hunter2pw@h/db",
                  secrets)
    assert "SECRETVALUE" not in text and "hunter2pw" not in text
    assert "sk-ant-zzzzzz" not in redact("x sk-ant-zzzzzz", [])


def test_resume_continues_sequence(conn):
    run_id = add_run(conn)
    _writer(conn, run_id).info("a")
    log = _writer(conn, run_id).resume()
    log.info("b")
    assert [r[0] for r in run_log_rows(conn, "collection", run_id)] == [1, 2]


def test_collection_run_writes_cli_lines(conn, fake_source, tmp_path):
    run_id = add_run(conn)
    run = claim_next_run(conn, "pc-1")
    log = _writer(conn, run.id)
    execute_run(conn, run, worker_id="pc-1", data_dir=tmp_path, env={}, log=log)
    rows = run_log_rows(conn, "collection", run_id)
    messages = [r[2] for r in rows]
    assert any(m.startswith("대상: 가짜 게시판") for m in messages)
    assert any(m.startswith("첨부파일 수집:") for m in messages)
    assert sum(m.startswith("[new] 100 2026-12-01 가짜 공고 0") for m in messages) == 1
    assert sum(m.startswith("[new]") for m in messages) == 3
    assert messages[-1].startswith("결과: new 3")
    assert get_run(conn, run_id)["status"] == "succeeded"


def test_collection_warning_level_and_exception_error_line(conn, fake_source, tmp_path):
    run_id = add_run(conn, options={"attachments": True})
    run = claim_next_run(conn, "pc-1")
    execute_run(conn, run, worker_id="pc-1", data_dir=tmp_path,
                env={"SEJONG_ATTACHMENTS_ENABLED": "true"}, log=_writer(conn, run.id))
    rows = run_log_rows(conn, "collection", run_id)
    assert any(r[1] == "warn" and r[2].startswith("경고: 첨부파일 수집이 켜져") for r in rows)

    run_id = add_run(conn)
    run = claim_next_run(conn, "pc-1")

    def boom(*a, **k):
        raise RuntimeError("터짐")

    execute_run(conn, run, worker_id="pc-1", data_dir=tmp_path, env={}, collect=boom,
                log=_writer(conn, run.id))
    rows = run_log_rows(conn, "collection", run_id)
    assert rows[-1][1] == "error" and "RuntimeError: 터짐" in rows[-1][2]


def test_worker_run_one_writes_logs(conn, fake_source, tmp_path):
    from sejong_pipeline.worker.__main__ import Worker

    run_id = add_run(conn)
    Worker(conn, wid="pc-1", data_dir=tmp_path, env={}, stop=lambda: False,
           logs_enabled=True).run_one()
    assert run_log_rows(conn, "collection", run_id)
