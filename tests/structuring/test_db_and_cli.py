"""DB 저장 + CLI (임시 DB, LLM_MOCK). 실제 API는 어디서도 부르지 않는다."""

import json

import pytest
from helpers import sample_notice

from sejong_pipeline.schema.validate import normalize_ws
from sejong_pipeline.structure import __main__ as cli
from sejong_pipeline.structuring import db, usage_log
from sejong_pipeline.structuring.mock import MockClient
from sejong_pipeline.structuring.postprocess import process
from sejong_pipeline.structuring.prompt import source_text
from sejong_pipeline.structuring.types import LlmResult


@pytest.fixture
def conn(connect):
    c = connect()
    c.execute("UPDATE notices SET current_record_id = NULL")
    c.execute("DELETE FROM scholarship_records")
    c.execute("DELETE FROM notices")
    return c


def add_notice(conn, n=1, *, source="sejong_board", status="collected", ntype="application",
               title=None, body=None, posted="2027-01-20") -> str:
    s = sample_notice()
    return str(conn.execute(
        "INSERT INTO notices (source, source_id, url, title, organization, posted_at, notice_type, "
        "body_text, content_hash, status, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, %s::notice_type, "
        "%s, %s, %s::notice_status, now()) RETURNING id",
        (source, f"{source}-{n}", f"https://example.com/{n}", title or s.title, "학생지원과", posted,
         ntype, body or s.body_text, f"hash{n}", status)).fetchone()[0])


def notice_row(conn, nid):
    return conn.execute("SELECT status::text, status_reason, current_record_id FROM notices "
                        "WHERE id = %s", (nid,)).fetchone()


def run_cli(args, monkeypatch, database_url, capsys, tmp_path, *, mock_db=True):
    monkeypatch.setenv("DATABASE_URL", database_url)
    flag = ["--allow-mock-db"] if mock_db and "--dry-run" not in args else []
    code = cli.main([*args, *flag, "--data-dir", str(tmp_path / "data"),
                     "--env-file", str(tmp_path / "none.env"), "--poll-seconds", "0"])
    return code, capsys.readouterr()


def outcome_for(notice):
    r = MockClient().structure(notice)
    return process(notice, r, normalize_ws(source_text(notice)))


# --- 선택 · 저장 ---

def test_select_only_collected_applications_without_admin_version(conn):
    a = add_notice(conn, 1)
    add_notice(conn, 2, status="published")
    add_notice(conn, 3, ntype="result")
    add_notice(conn, 4, source="kosaf_api")
    got = db.select_notices(conn, limit=10)
    assert {n.id for n in got} == {a, str(conn.execute(
        "SELECT id FROM notices WHERE source = 'kosaf_api'").fetchone()[0])}
    assert [n.id for n in db.select_notices(conn, source="sejong_board")] == [a]
    assert db.select_notices(conn, limit=1).__len__() == 1


def test_select_skips_admin_edited(conn):
    a = add_notice(conn, 1)
    rid = conn.execute("INSERT INTO scholarship_records (notice_id, version, record, structured_by, "
                       "created_by) VALUES (%s, 1, '{}', 'admin', '관리자') RETURNING id",
                       (a,)).fetchone()[0]
    conn.execute("UPDATE notices SET current_record_id = %s WHERE id = %s", (rid, a))
    assert db.select_notices(conn) == []


def test_apply_success_creates_version_and_publishes(conn):
    nid = add_notice(conn, 1)
    [n] = db.select_notices(conn)
    assert db.apply_outcome(conn, n, outcome_for(n), "claude-haiku-5-5") == "published"
    status, reason, cur = notice_row(conn, nid)
    assert (status, reason) == ("published", None) and cur is not None
    row = conn.execute("SELECT version, structured_by::text, model, record->>'name', notice_id "
                       "FROM scholarship_records WHERE id = %s", (cur,)).fetchone()
    assert row[:4] == (1, "llm", "claude-haiku-5-5", n.title) and str(row[4]) == nid
    # 원문이 바뀌어 다시 collected가 되면 새 버전 2
    conn.execute("UPDATE notices SET status = 'collected' WHERE id = %s", (nid,))
    [n2] = db.select_notices(conn)
    db.apply_outcome(conn, n2, outcome_for(n2), "claude-haiku-5-5")
    assert conn.execute("SELECT max(version), count(*) FROM scholarship_records").fetchone() == (2, 2)


def test_apply_failure_reasons(conn):
    ids = [add_notice(conn, i) for i in (1, 2, 3)]
    notices = {n.id: n for n in db.select_notices(conn)}
    for nid, res, reason in [
            (ids[0], LlmResult(None, "refusal"), "refusal"),
            (ids[1], LlmResult("{", "max_tokens"), "truncated"),
            (ids[2], LlmResult("{broken", "end_turn"), "invalid_output")]:
        n = notices[nid]
        out = process(n, res, "")
        assert db.apply_outcome(conn, n, out, "m") == "failed"
        assert notice_row(conn, nid)[:2] == ("failed", reason)
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0
    assert db.select_notices(conn) == []  # failed는 기본 제외
    assert len(db.select_notices(conn, retry_failed=True)) == 3


def test_apply_skips_admin_version_and_changed_content(conn):
    nid = add_notice(conn, 1)
    [n] = db.select_notices(conn)
    rid = conn.execute("INSERT INTO scholarship_records (notice_id, version, record, structured_by) "
                       "VALUES (%s, 1, '{}', 'admin') RETURNING id", (nid,)).fetchone()[0]
    conn.execute("UPDATE notices SET current_record_id = %s WHERE id = %s", (rid, nid))
    assert db.apply_outcome(conn, n, outcome_for(n), "m") == "skipped_admin"
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 1

    n2 = add_notice(conn, 2)
    [m] = [x for x in db.select_notices(conn) if x.id == n2]
    conn.execute("UPDATE notices SET content_hash = 'changed' WHERE id = %s", (n2,))
    assert db.apply_outcome(conn, m, outcome_for(m), "m") == "skipped_changed"
    assert notice_row(conn, n2)[0] == "collected"


def test_apply_is_atomic(conn):
    """공고 UPDATE가 실패하면 앞서 넣은 레코드 버전도 함께 롤백된다."""
    import psycopg

    nid = add_notice(conn, 1)
    [n] = db.select_notices(conn)
    conn.execute("CREATE FUNCTION pg_temp.boom() RETURNS trigger LANGUAGE plpgsql AS "
                 "$$ BEGIN RAISE EXCEPTION 'boom'; END $$")
    conn.execute("CREATE TRIGGER boom BEFORE UPDATE OF current_record_id ON notices "
                 "FOR EACH ROW EXECUTE FUNCTION pg_temp.boom()")
    try:
        with pytest.raises(psycopg.Error):
            db.apply_outcome(conn, n, outcome_for(n), "m")
    finally:
        conn.execute("DROP TRIGGER boom ON notices")
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0
    assert notice_row(conn, nid)[0] == "collected"


def test_record_fk_same_notice(conn):
    a, b = add_notice(conn, 1), add_notice(conn, 2)
    rid = conn.execute("INSERT INTO scholarship_records (notice_id, version, record, structured_by) "
                       "VALUES (%s, 1, '{}', 'llm') RETURNING id", (a,)).fetchone()[0]
    import psycopg

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("UPDATE notices SET current_record_id = %s WHERE id = %s", (rid, b))


def test_not_application_record_is_hidden(conn):
    nid = add_notice(conn, 1)
    [n] = db.select_notices(conn)
    rec = {"schema_version": "1", "source": {"type": "sejong_board", "source_id": "x"},
           "notice_type": "result", "name": "선발 결과"}
    out = process(n, LlmResult(json.dumps(rec), "end_turn"), "")
    assert db.apply_outcome(conn, n, out, "m") == "hidden"
    assert notice_row(conn, nid)[:2] == ("hidden", "not_application")


# --- CLI ---

def test_dry_run_prints_estimate_and_changes_nothing(conn, database_url, monkeypatch, capsys,
                                                     tmp_path):
    add_notice(conn, 1)
    code, out = run_cli(["--dry-run"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0
    assert "대상 1건" in out.out and "예상 입력 토큰" in out.out and "예상 비용" in out.out
    assert "LLM_MOCK" in out.out
    assert notice_row(conn, conn.execute("SELECT id FROM notices").fetchone()[0])[0] == "collected"
    assert not (tmp_path / "data/llm-usage.jsonl").exists()


def test_without_yes_stops(conn, database_url, monkeypatch, capsys, tmp_path):
    add_notice(conn, 1)
    code, out = run_cli([], monkeypatch, database_url, capsys, tmp_path)
    assert code == 1 and "--yes" in out.out
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0


def test_yes_runs_and_logs_usage(conn, database_url, monkeypatch, capsys, tmp_path):
    for i in (1, 2, 3):
        add_notice(conn, i)
    code, out = run_cli(["--yes", "--limit", "2"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "structured: 2" in out.out
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM notices WHERE status = 'collected'").fetchone()[0] == 1
    lines = (tmp_path / "data/llm-usage.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["mock"] is True
    assert json.loads(lines[0])["cost_usd"] == 0
    assert usage_log.totals(tmp_path / "data/llm-usage.jsonl")["calls"] == 0  # mock은 실제 합계에 제외
    assert "누적" in out.out


def test_cost_cap_refuses_even_with_yes(conn, database_url, monkeypatch, capsys, tmp_path):
    add_notice(conn, 1)
    monkeypatch.setenv("LLM_MOCK", "false")  # 추정만 본다: 상한을 0으로 두면 키 확인 전에...
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    # 실제 클라이언트 생성은 conftest가 막으므로 make_client를 가짜로 바꿔 상한 거부 경로만 본다
    monkeypatch.setattr(cli, "make_client", lambda env, state: (MockClient(), False))  # 상한 거부는 클라이언트 생성 전
    code, out = run_cli(["--yes", "--max-cost-usd", "0.0001"], monkeypatch, database_url, capsys,
                        tmp_path)
    assert code == 3 and "상한" in out.err
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0


def test_refusal_and_bad_output_via_cli_client(conn, database_url, monkeypatch, capsys, tmp_path):
    ids = [add_notice(conn, i) for i in (1, 2, 3, 4)]
    scenarios = {ids[0]: "refusal", ids[1]: "truncated", ids[2]: "bad_quote"}
    monkeypatch.setattr(cli, "make_client",
                        lambda env, state: (MockClient(scenarios, state_dir=state), True))
    code, out = run_cli(["--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0
    assert notice_row(conn, ids[0])[:2] == ("failed", "refusal")
    assert notice_row(conn, ids[1])[:2] == ("failed", "truncated")
    assert notice_row(conn, ids[2])[0] == "structured"  # 틀린 quote 조건은 unparsed로 옮겨 게시
    rec = conn.execute("SELECT record FROM scholarship_records WHERE id = %s",
                       (notice_row(conn, ids[2])[2],)).fetchone()[0]
    assert rec["unparsed"][-1]["evidence"] is None
    assert notice_row(conn, ids[3])[0] == "structured"
    assert "근거 검증 실패 1/" in out.out


def test_batch_submit_and_resume(conn, database_url, monkeypatch, capsys, tmp_path):
    for i in (1, 2):
        add_notice(conn, i)
    code, out = run_cli(["--batch", "--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "배치 제출: msgbatch_mock_" in out.out and "structured: 2" in out.out
    states = list((tmp_path / "data/llm-batches").glob("msgbatch_mock_*.json"))
    state = next(s for s in states if not s.name.endswith(".mock.json"))
    batch_id = state.stem
    assert sorted(json.loads(state.read_text())["notice_ids"]) == sorted(
        str(r[0]) for r in conn.execute("SELECT id FROM notices").fetchall())
    # 이미 처리된 배치를 다시 수거해도 중복 저장 없음
    code, out = run_cli(["--resume", batch_id], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "0건" in out.out
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 2


def test_batch_ctrl_c_saves_id_then_resume(conn, database_url, monkeypatch, capsys, tmp_path):
    ids = [add_notice(conn, i) for i in (1, 2)]

    class Slow(MockClient):
        def batch_status(self, batch_id):
            raise KeyboardInterrupt

    holder = {}

    def factory(env, state):
        holder["c"] = Slow(state_dir=state)
        return holder["c"], True

    monkeypatch.setattr(cli, "make_client", factory)
    code, out = run_cli(["--batch", "--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 130 and "--resume msgbatch_mock_" in out.out
    assert notice_row(conn, ids[0])[0] == "collected"
    batch_id = [w for w in out.out.split() if w.startswith("msgbatch_mock_")][-1]
    monkeypatch.setattr(cli, "make_client", lambda env, state: (MockClient(state_dir=state), True))
    code, out = run_cli(["--resume", batch_id], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "structured: 2" in out.out


def test_cli_requires_database_url(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["--dry-run", "--env-file", str(tmp_path / "none")]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_real_client_needs_key_and_is_never_built_in_tests(monkeypatch, tmp_path, capsys):
    from sejong_pipeline.structuring.factory import MissingApiKey, make_client

    monkeypatch.setenv("LLM_MOCK", "false")
    with pytest.raises(MissingApiKey):
        make_client(tmp_path / "none", tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    with pytest.raises(AssertionError, match="실제 Anthropic 클라이언트"):
        make_client(tmp_path / "none", tmp_path)  # conftest 차단 — 네트워크 이전에 막힌다
    assert "sk-test" not in capsys.readouterr().out


def test_dry_run_in_real_mode_needs_no_api_key(conn, database_url, monkeypatch, capsys, tmp_path):
    add_notice(conn, 1)
    monkeypatch.setenv("LLM_MOCK", "false")  # 키도 없고 클라이언트 생성도 막혀 있다 — 건드리면 실패
    code, out = run_cli(["--dry-run"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "실제 API" in out.out and "예상 비용" in out.out
    code, out = run_cli([], monkeypatch, database_url, capsys, tmp_path)  # --yes 없음
    assert code == 1


# --- mock 결과의 DB 쓰기 (항목 6) ---

def test_mock_db_write_needs_flag_and_never_publishes(conn, database_url, monkeypatch, capsys,
                                                      tmp_path):
    nid = add_notice(conn, 1)
    code, out = run_cli(["--yes"], monkeypatch, database_url, capsys, tmp_path, mock_db=False)
    assert code == 5 and "--allow-mock-db" in out.err
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0
    assert notice_row(conn, nid)[0] == "collected"
    # --dry-run은 플래그 없이도 된다
    code, _ = run_cli(["--dry-run"], monkeypatch, database_url, capsys, tmp_path, mock_db=False)
    assert code == 0
    code, out = run_cli(["--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0
    status, _, rec_id = notice_row(conn, nid)
    assert status == "structured"  # 게시(published)되지 않는다
    assert conn.execute("SELECT model, structured_by::text FROM scholarship_records WHERE id = %s",
                        (rec_id,)).fetchone() == ("mock", "llm")


def test_apply_outcome_publish_false_keeps_structured(conn):
    nid = add_notice(conn, 1)
    [n] = db.select_notices(conn)
    assert db.apply_outcome(conn, n, outcome_for(n), "mock", publish=False) == "structured"
    assert notice_row(conn, nid)[0] == "structured"


# --- 비용 상한은 최악 비용 기준 (항목 4) ---

def test_cost_cap_compares_worst_case_not_expected(conn, database_url, monkeypatch, capsys, tmp_path):
    from sejong_pipeline.structuring.cost import estimate_run

    add_notice(conn, 1)
    est = estimate_run(db.select_notices(conn), batch=False)
    assert est.cost_usd < est.worst_cost_usd
    monkeypatch.setenv("LLM_MOCK", "false")
    monkeypatch.setattr(cli, "make_client", lambda env, state: (MockClient(), False))
    cap = (est.cost_usd + est.worst_cost_usd) / 2  # 예상은 통과하지만 최악은 넘는 상한
    code, out = run_cli(["--yes", "--max-cost-usd", repr(cap)], monkeypatch, database_url, capsys,
                        tmp_path)
    assert code == 3 and "최악" in out.err
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 0
    _, out = run_cli(["--dry-run"], monkeypatch, database_url, capsys, tmp_path)
    assert "예상 비용" in out.out and "최악 비용" in out.out


def test_oversized_notice_is_excluded_from_run(conn, database_url, monkeypatch, capsys, tmp_path):
    ok = add_notice(conn, 1)
    big = add_notice(conn, 2, body="가" * 120_000)
    code, out = run_cli(["--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "제외 1건" in out.out and big in out.out
    assert notice_row(conn, ok)[0] == "structured" and notice_row(conn, big)[0] == "collected"


# --- 배치 중복 제출 방지 (항목 3) · 원문 변경 감지 (항목 5) ---

class InterruptedBatch(MockClient):
    def batch_status(self, batch_id):
        raise KeyboardInterrupt


def submit_interrupted(monkeypatch, database_url, capsys, tmp_path):
    monkeypatch.setattr(cli, "make_client",
                        lambda env, state: (InterruptedBatch(state_dir=state), True))
    code, out = run_cli(["--batch", "--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 130
    batch_id = [w for w in out.out.split() if w.startswith("msgbatch_mock_")][-1]
    monkeypatch.setattr(cli, "make_client", lambda env, state: (MockClient(state_dir=state), True))
    return batch_id


def state_of(tmp_path, batch_id):
    return json.loads((tmp_path / "data/llm-batches" / f"{batch_id}.json").read_text())


def test_duplicate_batch_submit_is_refused_until_collected(conn, database_url, monkeypatch, capsys,
                                                           tmp_path):
    ids = [add_notice(conn, i) for i in (1, 2)]
    batch_id = submit_interrupted(monkeypatch, database_url, capsys, tmp_path)
    assert state_of(tmp_path, batch_id)["collected"] is False
    for extra in (["--batch"], []):  # 일반 호출로도 같은 공고를 또 부르지 않는다
        code, out = run_cli([*extra, "--yes"], monkeypatch, database_url, capsys, tmp_path)
        assert code == 4 and f"--resume {batch_id}" in out.err
    assert len(list((tmp_path / "data/llm-batches").glob("msgbatch_mock_*.json"))) == 2  # 제출 1건뿐
    code, out = run_cli(["--resume", batch_id], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "structured: 2" in out.out
    assert state_of(tmp_path, batch_id)["collected"] is True
    add_notice(conn, 3)  # 수거가 끝났으니 새 공고는 제출된다
    code, out = run_cli(["--batch", "--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "structured: 1" in out.out
    assert all(notice_row(conn, i)[0] == "structured" for i in ids)


def test_batch_state_stores_content_hashes_and_collected_flag(conn, database_url, monkeypatch,
                                                              capsys, tmp_path):
    ids = [add_notice(conn, i) for i in (1, 2)]
    code, out = run_cli(["--batch", "--yes"], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0
    state = next(json.loads(p.read_text()) for p in (tmp_path / "data/llm-batches").glob("*.json")
                 if not p.name.endswith(".mock.json"))
    assert state["collected"] is True
    assert state["content_hashes"] == {ids[0]: "hash1", ids[1]: "hash2"}


def test_resume_discards_result_when_content_changed(conn, database_url, monkeypatch, capsys,
                                                     tmp_path):
    a, b = add_notice(conn, 1), add_notice(conn, 2)
    batch_id = submit_interrupted(monkeypatch, database_url, capsys, tmp_path)
    conn.execute("UPDATE notices SET content_hash = 'changed', body_text = %s WHERE id = %s",
                 ("완전히 다른 새 본문입니다. 신청기간은 3월 1일부터입니다.", a))
    code, out = run_cli(["--resume", batch_id], monkeypatch, database_url, capsys, tmp_path)
    assert code == 0 and "skipped_changed: 1" in out.out and "structured: 1" in out.out
    assert notice_row(conn, a)[:2] == ("collected", None) and notice_row(conn, a)[2] is None
    assert notice_row(conn, b)[0] == "structured"
    assert conn.execute("SELECT count(*) FROM scholarship_records").fetchone()[0] == 1
    assert state_of(tmp_path, batch_id)["collected"] is True
    # 바뀐 공고는 다시 구조화 대상이다
    assert [n.id for n in db.select_notices(conn)] == [a]
