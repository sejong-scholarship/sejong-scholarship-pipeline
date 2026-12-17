"""DbNoticeStore upsert 규칙 (tables.md `notices`)과 `import-files`. 임시 DB, 네트워크 없음."""

import json
import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sejong_pipeline import collect
from sejong_pipeline.collect import CollectOptions, run_collection
from sejong_pipeline.collect import __main__ as cli
from sejong_pipeline.sources.base import Attachment, RawNotice
from sejong_pipeline.store import FileNoticeStore, detect_change
from sejong_pipeline.store_db import DbNotReady, connect, import_files

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
T1 = T0 + timedelta(days=1)


def notice(body="본문", *, sid="896512", title="2026-2 장학금 신청 안내", source="sejong_board",
           fetched=T0, attachments=None, hidden_reason=None, posted=date(2026, 11, 20)):
    return RawNotice(source_type=source, source_id=sid, url="https://example.invalid/1",
                     title=title, department="학생지원과", posted_at=posted, body_text=body,
                     attachments=attachments or [], fetched_at=fetched, hidden_reason=hidden_reason)


def row(conn, sid="896512", source="sejong_board") -> dict:
    return conn.cursor(row_factory=dict_row).execute(
        "SELECT * FROM notices WHERE source = %s AND source_id = %s", (source, sid)).fetchone()


def add_record(conn, notice_id, by: str, version=1) -> str:
    rid = conn.execute(
        "INSERT INTO scholarship_records (notice_id, version, record, structured_by) "
        "VALUES (%s, %s, %s, %s::structured_by) RETURNING id",
        (notice_id, version, Jsonb({"x": 1}), by)).fetchone()[0]
    conn.execute("UPDATE notices SET current_record_id = %s WHERE id = %s", (rid, notice_id))
    return rid


def set_status(conn, status, sid="896512"):
    conn.execute("UPDATE notices SET status = %s::notice_status WHERE source_id = %s", (status, sid))


# ---------- upsert 규칙 ----------

def test_new_notice_is_inserted_as_collected(store, conn):
    assert store.get("sejong_board", "896512") is None
    assert store.save(notice(), change="new", notice_type="application") == "new"
    r = row(conn)
    assert (r["status"], r["status_reason"], r["needs_review"]) == ("collected", None, False)
    assert r["notice_type"] == "application" and r["organization"] == "학생지원과"
    assert r["url"] == "https://example.invalid/1" and r["current_record_id"] is None
    assert r["content_hash"] == notice().content_hash and r["fetched_at"] == T0
    assert r["posted_at"].astimezone(datetime.now().astimezone().tzinfo).tzinfo is not None
    assert r["attachments"] == [] and r["first_seen_at"] is not None


def test_get_round_trip_is_unchanged_for_detect_change(store):
    n = notice(attachments=[Attachment("a.pdf", "https://x/a.pdf", "pdf", text="자격요건"),
                            Attachment("b.hwp", "https://x/b.hwp", "hwp",
                                       skipped_reason="unsupported")])
    store.save(n, change="new", notice_type="application")
    got = store.get("sejong_board", "896512")
    assert got.posted_at == date(2026, 11, 20)  # 한국 날짜 그대로 (UTC 변환으로 하루 밀리지 않음)
    assert got.attachments[0].text == "자격요건" and got.attachments[1].skipped_reason == "unsupported"
    assert detect_change(got, n) == "unchanged"
    assert detect_change(got, notice(body="바뀐 본문", attachments=n.attachments)) == "changed"
    assert store.known_ids("sejong_board") == {"896512"} and store.known_ids("kosaf_api") == set()


def test_same_hash_only_updates_fetched_at(store, conn):
    store.save(notice(), change="new", notice_type="application")
    set_status(conn, "published")
    before = row(conn)
    assert store.save(notice(fetched=T1), change="unchanged", notice_type="application") \
        == "unchanged"
    after = row(conn)
    assert after["fetched_at"] == T1
    for col in ("status", "needs_review", "body_text", "content_hash", "updated_at", "title"):
        assert after[col] == before[col], col


def test_touch_updates_only_fetched_at(store, conn):
    store.save(notice(), change="new", notice_type="application")
    store.touch("sejong_board", "896512", T1)
    assert row(conn)["fetched_at"] == T1


def test_changed_without_record_goes_back_to_collected(store, conn):
    store.save(notice(), change="new", notice_type="application")
    set_status(conn, "failed")
    conn.execute("UPDATE notices SET status_reason = '구조화 실패' WHERE source_id = '896512'")
    assert store.save(notice("수정된 본문", fetched=T1), change="changed",
                      notice_type="application") == "changed"
    r = row(conn)
    assert (r["status"], r["status_reason"], r["needs_review"]) == ("collected", None, False)
    assert r["body_text"] == "수정된 본문" and r["fetched_at"] == T1
    assert r["content_hash"] == notice("수정된 본문").content_hash


def test_changed_with_llm_record_returns_to_collected(store, conn):
    store.save(notice(), change="new", notice_type="application")
    r = row(conn)
    rid = add_record(conn, r["id"], "llm")
    set_status(conn, "published")
    store.save(notice("수정된 본문", fetched=T1), change="changed", notice_type="application")
    after = row(conn)
    assert (after["status"], after["needs_review"]) == ("collected", False)
    assert after["current_record_id"] == rid  # 이전 구조화 버전은 그대로 연결 (3주차가 새 버전을 만든다)


def test_changed_with_admin_record_sets_needs_review_and_keeps_status(store, conn):
    store.save(notice(), change="new", notice_type="application")
    r = row(conn)
    rid = add_record(conn, r["id"], "admin")
    set_status(conn, "published")
    store.save(notice("수정된 본문", fetched=T1), change="changed", notice_type="application")
    after = row(conn)
    assert after["needs_review"] is True and after["status"] == "published"
    assert after["current_record_id"] == rid and after["body_text"] == "수정된 본문"
    # 한 번 켜진 needs_review는 같은 해시 재수집이나 다음 변경으로 꺼지지 않는다 (관리자가 끈다)
    store.save(notice("수정된 본문", fetched=T1), change="unchanged", notice_type="application")
    store.save(notice("또 수정", fetched=T1), change="changed", notice_type="application")
    assert row(conn)["needs_review"] is True


@pytest.mark.parametrize("ntype", ["result", "payment", "other"])
def test_non_application_is_hidden(store, conn, ntype):
    store.save(notice(), change="new", notice_type=ntype)
    r = row(conn)
    assert (r["status"], r["status_reason"], r["notice_type"]) == ("hidden", "not_application",
                                                                   ntype)


def test_hidden_on_change_even_with_record_and_unhidden_when_application_again(store, conn):
    store.save(notice(), change="new", notice_type="application")
    add_record(conn, row(conn)["id"], "llm")
    store.save(notice("바뀜", fetched=T1), change="changed", notice_type="result")
    assert (row(conn)["status"], row(conn)["status_reason"]) == ("hidden", "not_application")
    # 분류가 다시 application이 되고 본문이 또 바뀌면 재구조화 대기
    store.save(notice("또 바뀜", fetched=T1), change="changed", notice_type="application")
    r = row(conn)
    assert (r["status"], r["status_reason"]) == ("collected", None)


def test_source_hidden_reason_not_target(store, conn):
    n = notice(source="kosaf_api", sid="abcd", hidden_reason="not_target")
    store.save(n, change="new", notice_type="application")
    r = row(conn, "abcd", "kosaf_api")
    assert (r["status"], r["status_reason"]) == ("hidden", "not_target")
    # 출처 사유가 신청 공고 아님보다 우선
    n2 = notice(source="kosaf_api", sid="efgh", hidden_reason="not_target")
    store.save(n2, change="new", notice_type="other")
    assert row(conn, "efgh", "kosaf_api")["status_reason"] == "not_target"


def test_unique_source_source_id_across_sources(store, conn):
    store.save(notice(), change="new", notice_type="application")
    store.save(notice(source="kosaf_api"), change="new", notice_type="application")
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 2


def test_requires_notices_tables():
    admin = os.environ.get("WORKER_TEST_ADMIN_URL", "dbname=postgres")  # 여기엔 notices가 없다
    with pytest.raises(DbNotReady):
        connect(admin)


# ---------- 레코드 없는 행 · 관리자 숨김 · 사유 유지 ----------

def _stored(store, conn, **cols):
    store.save(notice(), change="new", notice_type="application")
    for k, v in cols.items():
        conn.execute(f"UPDATE notices SET {k} = %s::notice_status WHERE source_id = '896512'"
                     if k == "status" else
                     f"UPDATE notices SET {k} = %s WHERE source_id = '896512'", (v,))


@pytest.mark.parametrize("reason", [None, "관리자 숨김", "스팸", "not_application_manual"])
def test_changed_keeps_admin_hidden_without_record(store, conn, reason):
    _stored(store, conn, status="hidden", status_reason=reason)
    store.save(notice("바뀐 본문", fetched=T1), change="changed", notice_type="application")
    r = row(conn)
    assert (r["status"], r["status_reason"], r["needs_review"]) == ("hidden", reason, False)
    assert r["body_text"] == "바뀐 본문"  # 원문은 갱신


def test_changed_keeps_admin_hidden_even_if_collector_would_hide_for_other_reason(store, conn):
    _stored(store, conn, status="hidden", status_reason="관리자 사유")
    store.save(notice("바뀜", fetched=T1), change="changed", notice_type="result")
    assert (row(conn)["status"], row(conn)["status_reason"]) == ("hidden", "관리자 사유")


@pytest.mark.parametrize("old_reason", ["not_application", "not_target"])
def test_changed_reclassifies_collector_hidden_without_record(store, conn, old_reason):
    _stored(store, conn, status="hidden", status_reason=old_reason)
    store.save(notice("바뀜", fetched=T1), change="changed", notice_type="application")
    r = row(conn)
    assert (r["status"], r["status_reason"]) == ("collected", None)
    store.save(notice("또 바뀜", fetched=T1), change="changed", notice_type="result")
    assert (row(conn)["status"], row(conn)["status_reason"]) == ("hidden", "not_application")


def test_changed_failed_without_record_is_reclassified(store, conn):
    _stored(store, conn, status="failed", status_reason="구조화 실패")
    store.save(notice("바뀜", fetched=T1), change="changed", notice_type="result")
    assert (row(conn)["status"], row(conn)["status_reason"]) == ("hidden", "not_application")


def test_status_reason_is_kept_when_status_is_kept(store, conn):
    _stored(store, conn)
    add_record(conn, row(conn)["id"], "admin")
    conn.execute("UPDATE notices SET status = 'published', status_reason = '관리자 메모' "
                 "WHERE source_id = '896512'")
    store.save(notice("바뀜", fetched=T1), change="changed", notice_type="application")
    r = row(conn)
    assert (r["status"], r["status_reason"], r["needs_review"]) == ("published", "관리자 메모", True)


# ---------- run_collection + DB ----------

class OneShotSource:
    source_type = "fake_board"

    def __init__(self):
        self.bodies = {"1": "본문1", "2": "본문2"}

    def build(self, client, attachments_enabled):
        return self

    def list_notices(self, *, since=None, max_pages=None):
        from sejong_pipeline.sources.base import NoticeRef

        for sid in self.bodies:
            yield NoticeRef("fake_board", sid, f"https://fake.invalid/{sid}", f"신청 안내 {sid}",
                            "학생지원과", date(2026, 12, 1))

    def fetch_notice(self, ref):
        return RawNotice(ref.source_type, ref.source_id, ref.url, ref.title, ref.department,
                         ref.posted_at, body_text=self.bodies[ref.source_id], fetched_at=T0)


def test_run_collection_counts_match_with_db_store(store, conn, tmp_path, monkeypatch):
    src = OneShotSource()
    monkeypatch.setitem(collect.SOURCES, "fake-board",
                        collect.SourceSpec("가짜", "https://fake.invalid/", src.build))
    opts = lambda **kw: CollectOptions(data_dir=tmp_path, store=store,
                                       client=collect.PoliteClient(), **kw)
    first = run_collection("fake-board", opts())
    assert first.counts == {"new": 2, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    second = run_collection("fake-board", opts())
    assert second.counts["unchanged"] == 2
    src.bodies["2"] = "본문2 수정"
    third = run_collection("fake-board", opts())
    assert (third.counts["changed"], third.counts["unchanged"]) == (1, 1)
    only_new = run_collection("fake-board", opts(only_new=True))
    assert only_new.counts["skipped"] == 2
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 2
    assert not (tmp_path / "runs").exists()  # DB 저장소는 파일 실행 기록을 만들지 않는다


# ---------- import-files ----------

def seed_files(root, n=3):
    fs = FileNoticeStore(root)
    for i in range(n):
        fs.save(notice(f"본문{i}", sid=str(1000 + i), title=f"신청 안내 {i}"),
                change="new", notice_type="application" if i < 2 else "result")
    fs.record_run({"started_at": "2026-12-01T00:00:00+00:00", "source": "sejong_board"})
    return root / "sejong_board"


def test_import_files_is_idempotent_and_applies_rules(store, conn, tmp_path):
    folder = seed_files(tmp_path / "raw")
    lines = []
    counts = import_files(folder, store, progress=lines.append)
    assert counts == {"new": 3, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    assert row(conn, "1002")["status"] == "hidden"  # result → hidden/not_application
    assert row(conn, "1000")["status"] == "collected"
    assert row(conn, "1000")["first_seen_at"] == T0  # 파일의 first_collected_at 보존
    again = import_files(folder, store, progress=lambda m: None)
    assert again == {"new": 0, "changed": 0, "unchanged": 3, "skipped": 0, "failed": 0}
    # 파일 쪽 본문이 바뀌면 changed
    FileNoticeStore(tmp_path / "raw").save(
        notice("바뀐 본문", sid="1000", title="신청 안내 0", fetched=T1),
        change="changed", notice_type="application")
    assert import_files(folder, store, progress=lambda m: None)["changed"] == 1
    assert row(conn, "1000")["body_text"] == "바뀐 본문"
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 3


def test_import_files_counts_broken_files_as_failed(store, tmp_path):
    folder = seed_files(tmp_path / "raw", n=1)
    (folder / "broken.json").write_text("{ not json", encoding="utf-8")
    (folder / "no_notice.json").write_text(json.dumps({"x": 1}), encoding="utf-8")
    counts = import_files(folder, store, progress=lambda m: None)
    assert counts["new"] == 1 and counts["failed"] == 2


def test_import_root_folder_skips_runs(store, tmp_path):
    seed_files(tmp_path / "raw")
    counts = import_files(tmp_path / "raw", store, progress=lambda m: None)
    assert counts["new"] == 3 and counts["failed"] == 0


def write_copy(folder, name, n):
    """`n`을 FileNoticeStore 형식으로 `<folder>/<name>/sejong_board/<id>.json`에 쓴다."""
    FileNoticeStore(folder / name).save(n, change="new", notice_type="application")
    return folder / name


def test_import_files_does_not_overwrite_newer_db_row_with_older_file(store, conn, tmp_path):
    store.save(notice("DB의 새 본문", fetched=T1), change="new", notice_type="application")
    folder = write_copy(tmp_path, "old", notice("오래된 파일 본문", fetched=T0))
    counts = import_files(folder, store, progress=lambda m: None)
    assert counts["skipped"] == 1 and counts["changed"] == 0 and counts["failed"] == 0
    r = row(conn)
    assert r["body_text"] == "DB의 새 본문" and r["fetched_at"] == T1


def test_import_files_older_file_with_same_hash_does_not_move_fetched_at_back(store, conn,
                                                                            tmp_path):
    store.save(notice(fetched=T1), change="new", notice_type="application")
    counts = import_files(write_copy(tmp_path, "old", notice(fetched=T0)), store,
                          progress=lambda m: None)
    assert counts["new"] == counts["changed"] == 0 and row(conn)["fetched_at"] == T1


def test_import_files_newer_file_updates_db(store, conn, tmp_path):
    store.save(notice("DB 본문", fetched=T0), change="new", notice_type="application")
    folder = write_copy(tmp_path, "new", notice("파일의 새 본문", fetched=T1))
    assert import_files(folder, store, progress=lambda m: None)["changed"] == 1
    assert (row(conn)["body_text"], row(conn)["fetched_at"]) == ("파일의 새 본문", T1)


@pytest.mark.parametrize("newest_first", [True, False])
def test_import_files_same_source_id_in_many_files_uses_newest_only(store, conn, tmp_path,
                                                                    newest_first):
    names = ("a", "z") if newest_first else ("z", "a")
    write_copy(tmp_path, names[0], notice("가장 새 본문", fetched=T1 + timedelta(days=1)))
    write_copy(tmp_path, names[1], notice("옛 본문", fetched=T0))
    write_copy(tmp_path, "m", notice("중간 본문", fetched=T1))
    counts = import_files(tmp_path, store, progress=lambda m: None)
    assert counts["new"] == 1 and counts["skipped"] == 2 and counts["failed"] == 0
    assert row(conn)["body_text"] == "가장 새 본문"


def test_import_files_finds_files_under_a_parent_named_runs(store, conn, tmp_path):
    folder = seed_files(tmp_path / "runs" / "backup" / "raw")
    counts = import_files(folder, store, progress=lambda m: None)
    assert counts["new"] == 3 and counts["failed"] == 0
    # 가져오는 폴더 안의 runs/는 여전히 건너뛴다
    assert import_files(folder.parent, store, progress=lambda m: None)["new"] == 0


def test_import_files_strips_nul(store, conn, tmp_path):
    folder = write_copy(tmp_path, "n", notice("가\x00나", fetched=T0, title="제\x00목"))
    assert import_files(folder, store, progress=lambda m: None)["new"] == 1
    assert (row(conn)["body_text"], row(conn)["title"]) == ("가나", "제목")


# ---------- DB 오류 격리 · NUL ----------

class FlakyStore:
    """DB 저장소를 감싸 특정 글에서 오류를 낸다."""

    def __init__(self, inner, fail_on, exc):
        self.inner, self.fail_on, self.exc = inner, fail_on, exc

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def save(self, notice, **kw):
        if notice.source_id == self.fail_on:
            raise self.exc
        return self.inner.save(notice, **kw)


def _run_fake(store, tmp_path, monkeypatch, src=None):
    src = src or OneShotSource()
    monkeypatch.setitem(collect.SOURCES, "fake-board",
                        collect.SourceSpec("가짜", "https://fake.invalid/", src.build))
    return run_collection("fake-board", CollectOptions(
        data_dir=tmp_path, store=store, client=collect.PoliteClient()))


def test_data_error_on_one_notice_fails_only_that_notice(store, tmp_path, monkeypatch):
    flaky = FlakyStore(store, "1", psycopg.errors.UntranslatableCharacter("bad"))
    result = _run_fake(flaky, tmp_path, monkeypatch)
    assert result.counts["new"] == 1 and result.counts["failed"] == 1
    assert [e["source_id"] for e in result.errors] == ["1"]
    assert store.known_ids("fake_board") == {"2"}


def test_operational_error_stops_the_run(store, tmp_path, monkeypatch):
    flaky = FlakyStore(store, "1", psycopg.OperationalError("connection lost"))
    with pytest.raises(psycopg.OperationalError):
        _run_fake(flaky, tmp_path, monkeypatch)


def test_counts_follow_save_return_value(store, tmp_path, monkeypatch):
    class Racy(FlakyStore):
        def save(self, notice, **kw):
            self.inner.save(notice, **kw)
            return "unchanged"  # 다른 실행이 먼저 저장한 경우

    result = _run_fake(Racy(store, None, None), tmp_path, monkeypatch)
    assert result.counts["unchanged"] == 2 and result.counts["new"] == 0


def test_nul_characters_are_stripped_before_saving(store, conn, tmp_path, monkeypatch):
    src = OneShotSource()
    src.bodies["1"] = "본\x00문"
    orig = src.fetch_notice

    def fetch(ref):
        n = orig(ref)
        n.title = n.title + "\x00"
        n.attachments = [Attachment("a\x00.pdf", "https://x/a.pdf", "pdf", text="첨\x00부")]
        n.refresh_hash()
        return n

    src.fetch_notice = fetch
    result = _run_fake(store, tmp_path, monkeypatch, src)
    assert result.counts["new"] == 2 and result.counts["failed"] == 0
    r = row(conn, "1", "fake_board")
    assert r["body_text"] == "본문" and r["title"] == "신청 안내 1"
    assert r["attachments"][0]["name"] == "a.pdf" and r["attachments"][0]["text"] == "첨부"
    again = _run_fake(store, tmp_path, monkeypatch, src)  # 해시도 정리된 값이라 unchanged
    assert again.counts["unchanged"] == 2


# ---------- CLI ----------

def test_cli_import_files_with_nothing_to_import_warns_and_exits_1(conn, database_url, tmp_path,
                                                                   monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", database_url)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["import-files", "--from", str(empty)]) == 1
    assert "가져올 파일이 없다" in capsys.readouterr().err


def test_cli_import_files(conn, database_url, tmp_path, monkeypatch, capsys):
    folder = seed_files(tmp_path / "raw")
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert cli.main(["import-files", "--from", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "new 3" in out and "sejong_scholarship_worker_test_" in out
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 3
    assert cli.main(["import-files", "--from", str(folder)]) == 0
    assert "unchanged 3" in capsys.readouterr().out


def test_cli_import_files_needs_database_url_and_folder(tmp_path, capsys):
    assert cli.main(["import-files", "--from", str(tmp_path / "nope")]) == 2
    assert cli.main(["import-files", "--from", str(tmp_path)]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_cli_import_never_prints_password(tmp_path, monkeypatch, capsys):
    pw = "pw" + "-hidden"
    monkeypatch.setenv("DATABASE_URL", f"postgresql://me:{pw}@127.0.0.1:1/none")
    assert cli.main(["import-files", "--from", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert pw not in captured.out + captured.err


@pytest.fixture
def fake_board(monkeypatch):
    src = OneShotSource()
    monkeypatch.setitem(collect.SOURCES, "fake-board",
                        collect.SourceSpec("가짜", "https://fake.invalid/", src.build))
    return src


def test_cli_collect_without_database_url_falls_back_to_file(fake_board, tmp_path, capsys):
    assert cli.main(["fake-board", "--data-dir", str(tmp_path / "raw"),
                     "--env-file", str(tmp_path / "none")]) == 0
    out = capsys.readouterr().out
    assert "DATABASE_URL" in out and "--store file" in out
    assert (tmp_path / "raw/fake_board/1.json").exists()


def test_cli_collect_explicit_db_without_url_is_an_error(fake_board, tmp_path, capsys):
    assert cli.main(["fake-board", "--store", "db", "--data-dir", str(tmp_path / "raw"),
                     "--env-file", str(tmp_path / "none")]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err
    assert not (tmp_path / "raw").exists()


def test_cli_collect_default_store_is_db_when_url_present(fake_board, conn, database_url,
                                                          tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert cli.main(["fake-board", "--data-dir", str(tmp_path / "raw")]) == 0
    out = capsys.readouterr().out
    assert "저장소: DB" in out and "new 2" in out
    assert conn.execute("SELECT count(*) FROM notices WHERE source = 'fake_board'"
                        ).fetchone()[0] == 2
    assert not (tmp_path / "raw/fake_board").exists()
    assert cli.main(["fake-board", "--data-dir", str(tmp_path / "raw")]) == 0
    assert "unchanged 2" in capsys.readouterr().out


def test_cli_store_file_ignores_database_url(fake_board, conn, database_url, tmp_path,
                                             monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert cli.main(["fake-board", "--store", "file", "--data-dir", str(tmp_path / "raw")]) == 0
    assert (tmp_path / "raw/fake_board/1.json").exists()
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 0


def test_cli_dry_run_never_touches_the_database(fake_board, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://me@127.0.0.1:1/none")  # 접속하면 실패
    assert cli.main(["fake-board", "--dry-run", "--data-dir", str(tmp_path / "raw")]) == 0
    assert "목록" in capsys.readouterr().out
