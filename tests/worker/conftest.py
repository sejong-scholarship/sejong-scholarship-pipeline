"""워커 테스트 공용: 임시 PostgreSQL DB + 네트워크 없는 가짜 출처.

DB(`database_url`·`connect`)는 `tests/conftest.py`의 임시 DB를 쓴다.
"""

from __future__ import annotations

from datetime import date

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from sejong_pipeline import collect
from sejong_pipeline.collect import SourceSpec
from sejong_pipeline.sources.base import NoticeRef, RawNotice


@pytest.fixture(autouse=True)
def _no_attachment_env(monkeypatch):
    monkeypatch.delenv("SEJONG_ATTACHMENTS_ENABLED", raising=False)


@pytest.fixture
def conn(connect):
    c = connect()
    # 임시 테스트 DB 안에서만 테스트 사이 데이터를 비운다
    c.execute("DELETE FROM scholarship_records")
    c.execute("DELETE FROM notices")
    c.execute("DELETE FROM collection_runs")
    c.execute("DELETE FROM collection_schedules")
    c.execute("DELETE FROM structuring_runs")
    c.execute("DELETE FROM run_logs")
    return c


def add_run(conn, *, source="fake_board", options=None, status="queued", trigger="manual",
            requested_at_offset: str | None = None, **cols) -> str:
    names = ["source", "trigger", "options", "status", *cols]
    values = [source, trigger, Jsonb(options or {}), status, *cols.values()]
    query = sql.SQL("INSERT INTO collection_runs ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, names)),
        sql.SQL(", ").join(sql.Placeholder() * len(names)))
    run_id = conn.execute(query, values).fetchone()[0]
    if requested_at_offset is not None:
        conn.execute("UPDATE collection_runs SET requested_at = now() + %s::interval "
                     "WHERE id = %s", (requested_at_offset, run_id))
    return run_id


def get_run(conn, run_id) -> dict:
    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    return cur.execute("SELECT * FROM collection_runs WHERE id = %s", (run_id,)).fetchone()


class FakeSource:
    """네트워크 없는 출처. `on_ref(i, ref)`로 목록 도중 동작(취소 요청 등)을 끼워 넣는다."""

    source_type = "fake_board"

    def __init__(self, n: int = 3):
        self.refs = [NoticeRef("fake_board", str(100 + i), f"https://fake.invalid/{100 + i}",
                               f"가짜 공고 {i}", "학생지원과", date(2026, 12, 1))
                     for i in range(n)]
        self.on_ref = None
        self.list_error: BaseException | None = None
        self.built_with_attachments: list[bool] = []

    def build(self, client, attachments_enabled: bool):
        self.built_with_attachments.append(attachments_enabled)
        return self

    def list_notices(self, *, since=None, max_pages=None):
        if self.list_error is not None:
            raise self.list_error
        for i, ref in enumerate(self.refs):
            if self.on_ref is not None:
                self.on_ref(i, ref)
            yield ref

    def fetch_notice(self, ref):
        return RawNotice(ref.source_type, ref.source_id, ref.url, ref.title, ref.department,
                         ref.posted_at, body_text=f"{ref.title} 본문")


@pytest.fixture
def fake_source(monkeypatch) -> FakeSource:
    src = FakeSource()
    monkeypatch.setitem(collect.SOURCES, "fake-board",
                        SourceSpec("가짜 게시판", "https://fake.invalid/", src.build))
    return src


NOTICE_BODY = ("2027학년도 1학기 테스트장학금 신청을 받습니다.\n"
               "■ 자격요건\n① 2학년 재학생으로 직전학기 평점 3.5점 이상인 자\n"
               "② 징계사실이 없는 자\n■ 장학금액 : 50만원\n"
               "■ 신청기간 : 2027년 2월 1일(월) ~ 2월 10일(수) 오후4시까지\n")


def add_notice(conn, n=1, *, source="sejong_board", status="collected") -> str:
    return str(conn.execute(
        "INSERT INTO notices (source, source_id, url, title, organization, posted_at, notice_type, "
        "body_text, content_hash, status, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, "
        "'application'::notice_type, %s, %s, %s::notice_status, now()) RETURNING id",
        (source, f"{source}-{n}", f"https://example.com/{n}", f"2027-1 테스트장학금 {n}",
         "학생지원과", "2027-01-20", NOTICE_BODY, f"hash{n}", status)).fetchone()[0])


def add_structuring_run(conn, *, status="estimating", options=None, estimate=None, **cols) -> str:
    names = ["status", "options", "estimate", *cols]
    values = [status, Jsonb(options if options is not None else {"limit": 50}),
              None if estimate is None else Jsonb(estimate), *cols.values()]
    query = sql.SQL("INSERT INTO structuring_runs ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, names)),
        sql.SQL(", ").join(sql.Placeholder() * len(names)))
    return conn.execute(query, values).fetchone()[0]


def get_structuring_run(conn, run_id) -> dict:
    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    return cur.execute("SELECT * FROM structuring_runs WHERE id = %s", (run_id,)).fetchone()


def run_log_rows(conn, run_kind, run_id) -> list[tuple]:
    return conn.execute("SELECT seq, level, message FROM run_logs WHERE run_kind = %s "
                        "AND run_id = %s ORDER BY seq", (run_kind, run_id)).fetchall()
