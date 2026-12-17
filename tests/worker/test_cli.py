"""워커 CLI (`--once`)."""

from conftest import add_run, get_run

from sejong_pipeline.worker import __main__ as cli


def test_once_processes_one_queued_run(conn, database_url, fake_source, tmp_path, monkeypatch,
                                       capsys):
    monkeypatch.setenv("DATABASE_URL", database_url)
    first = add_run(conn, requested_at_offset="-1 minute")
    second = add_run(conn, source="other_board")
    code = cli.main(["--once", "--data-dir", str(tmp_path), "--env-file", str(tmp_path / "none")])
    assert code == 0
    assert get_run(conn, first)["status"] == "succeeded"
    assert get_run(conn, second)["status"] == "queued"
    out = capsys.readouterr().out
    assert "첨부파일 수집 스위치" in out and "꺼짐" in out
    assert "succeeded" in out


def test_once_with_empty_queue(conn, database_url, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert cli.main(["--once", "--data-dir", str(tmp_path),
                     "--env-file", str(tmp_path / "none")]) == 0
    assert "대기열 비어 있음" in capsys.readouterr().out


def test_missing_database_url(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["--once", "--env-file", str(tmp_path / "none")]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_describe_db_hides_password():
    text = cli.describe_db("postgresql://me:secret@localhost:5432/sejong_scholarship_dev")
    assert "secret" not in text and "sejong_scholarship_dev" in text and "localhost" in text


def test_worker_once_enqueues_due_schedule_then_runs_it(conn, fake_source, tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from psycopg.types.json import Jsonb

    conn.execute("INSERT INTO collection_schedules (source, enabled, times, options, updated_at) "
                 "VALUES ('fake_board', true, %s, %s, now())",
                 (["07:00"], Jsonb({"maxPages": 1, "onlyNew": True})))
    stale = add_run(conn, source="old_board", status="running")
    conn.execute("UPDATE collection_runs SET heartbeat_at = now() - interval '10 minutes' "
                 "WHERE id = %s", (stale,))
    now = datetime(2026, 12, 17, 7, 0, 20, tzinfo=ZoneInfo("Asia/Seoul"))
    worker = cli.Worker(conn, wid="pc-1", data_dir=tmp_path, env={}, stop=lambda: False,
                        now=lambda: now)
    worker.loop(poll=0, once=True)
    assert get_run(conn, stale)["error"] == "worker lost"
    row = conn.execute("SELECT trigger, status, options FROM collection_runs "
                       "WHERE source = 'fake_board'").fetchone()
    assert row == ("schedule", "succeeded", {"maxPages": 1, "onlyNew": True})
