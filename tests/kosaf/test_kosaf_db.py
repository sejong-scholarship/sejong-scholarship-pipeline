"""kosaf_api 출처가 DB 저장소·워커·CLI에서 동작한다 (가짜 API, 임시 DB)."""

import os

import pytest
from psycopg.rows import dict_row
from test_kosaf_api import FakeOdcloud, source_id_for

from sejong_pipeline import collect
from sejong_pipeline.collect import CollectOptions, run_collection
from sejong_pipeline.collect import __main__ as cli
from sejong_pipeline.store_db import DbNoticeStore
from sejong_pipeline.worker import __main__ as worker_cli

FAKE_KEY = "dummy" + "-value"


@pytest.fixture
def conn(connect):
    c = connect()
    c.execute("DELETE FROM scholarship_records")
    c.execute("DELETE FROM notices")
    c.execute("DELETE FROM collection_runs")
    return c


@pytest.fixture
def odcloud(monkeypatch):
    fake = FakeOdcloud()
    monkeypatch.setattr(collect, "make_client_for", lambda options, spec: fake.client())
    return fake


def notices(conn) -> dict[str, dict]:
    rows = conn.cursor(row_factory=dict_row).execute(
        "SELECT * FROM notices WHERE source = 'kosaf_api'").fetchall()
    return {r["source_id"]: r for r in rows}


def check_rows(conn):
    rows = notices(conn)
    assert len(rows) == 4
    ok = rows[source_id_for("광주남구장학회", "행복나눔 장학생")]
    assert (ok["status"], ok["notice_type"], ok["organization"]) == ("collected", "application",
                                                                    "광주남구장학회")
    assert ok["url"] == "https://namgu.example.invalid"
    assert "학자금유형구분: 지역연고" in ok["body_text"]
    two_year = rows[source_id_for("예시재단", "2~3년제 전용 장학금")]
    assert (two_year["status"], two_year["status_reason"]) == ("hidden", "not_target")
    assert two_year["url"] is None  # 빈 홈페이지 주소
    loan = rows[source_id_for("예시은행", "학자금 대출 상품")]
    assert (loan["notice_type"], loan["status"], loan["status_reason"]) == (
        "other", "hidden", "not_application")


def test_run_collection_stores_kosaf_rows_in_db(conn, odcloud, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", FAKE_KEY)
    opts = CollectOptions(data_dir=tmp_path, store=DbNoticeStore(conn))
    first = run_collection("kosaf-api", opts)
    assert first.counts["new"] == 4 and not first.errors
    check_rows(conn)
    again = run_collection("kosaf-api", opts)
    assert again.counts == {"new": 0, "changed": 0, "unchanged": 4, "skipped": 0, "failed": 0}


def test_cli_kosaf_api_to_db(conn, odcloud, database_url, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", FAKE_KEY)
    assert cli.main(["kosaf-api", "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "new 4" in out and "4년제 대학생 대상 2건" in out and FAKE_KEY not in out
    check_rows(conn)


def test_cli_reads_key_only_from_env_file_line(conn, odcloud, tmp_path, monkeypatch, capsys):
    env = tmp_path / "my.env"
    env.write_text("OTHER_VALUE=nope\nDATA_GO_KR_SERVICE_KEY=fromfile\n", encoding="utf-8")
    assert cli.main(["kosaf-api", "--dry-run", "--env-file", str(env),
                     "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "fromfile" not in out and "nope" not in out and "목록 4건" in out
    assert "DATA_GO_KR_SERVICE_KEY" not in os.environ  # .env 값을 프로세스 환경에 넣지 않는다


def test_worker_runs_kosaf_api_and_writes_notices(conn, odcloud, database_url, tmp_path,
                                                  monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", FAKE_KEY)
    run_id = conn.execute("INSERT INTO collection_runs (source, trigger) "
                          "VALUES ('kosaf_api', 'manual') RETURNING id").fetchone()[0]
    assert worker_cli.main(["--once", "--data-dir", str(tmp_path),
                            "--env-file", str(tmp_path / "none")]) == 0
    run = conn.cursor(row_factory=dict_row).execute(
        "SELECT status, result, error FROM collection_runs WHERE id = %s", (run_id,)).fetchone()
    assert run["status"] == "succeeded", run
    assert run["result"]["counts"]["new"] == 4
    check_rows(conn)
    assert not (tmp_path / "kosaf_api").exists()  # 파일 저장소를 쓰지 않았다


def test_worker_missing_key_marks_run_failed_without_leaking(conn, database_url, tmp_path,
                                                             monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY", raising=False)
    run_id = conn.execute("INSERT INTO collection_runs (source, trigger) "
                          "VALUES ('kosaf_api', 'manual') RETURNING id").fetchone()[0]
    assert worker_cli.main(["--once", "--data-dir", str(tmp_path),
                            "--env-file", str(tmp_path / "none")]) == 0
    run = conn.cursor(row_factory=dict_row).execute(
        "SELECT status, error FROM collection_runs WHERE id = %s", (run_id,)).fetchone()
    assert run["status"] == "failed"
    assert "DATA_GO_KR_SERVICE_KEY" in run["error"]


def test_worker_reads_key_from_env_file_without_touching_os_environ(
        conn, odcloud, database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    env = tmp_path / "my.env"
    env.write_text(f"DATA_GO_KR_SERVICE_KEY={FAKE_KEY}\n", encoding="utf-8")
    run_id = conn.execute("INSERT INTO collection_runs (source, trigger) "
                          "VALUES ('kosaf_api', 'manual') RETURNING id").fetchone()[0]
    assert worker_cli.main(["--once", "--data-dir", str(tmp_path), "--env-file", str(env)]) == 0
    status = conn.execute("SELECT status FROM collection_runs WHERE id = %s",
                          (run_id,)).fetchone()[0]
    assert status == "succeeded"
    assert "DATA_GO_KR_SERVICE_KEY" not in os.environ
