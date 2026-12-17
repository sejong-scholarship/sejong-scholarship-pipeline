"""워커 테스트 공용: 임시 PostgreSQL DB + 네트워크 없는 가짜 출처.

DB: `WORKER_TEST_ADMIN_URL`(기본 로컬 소켓의 `postgres` DB)에 접속해
`sejong_scholarship_worker_test_<랜덤>` DB를 만들고, `tests/sql/collection_runs.sql`을 적용한 뒤
세션이 끝나면 그 DB만 지운다. 개발 DB·BE 테스트 DB는 건드리지 않는다.
PostgreSQL에 접속할 수 없으면 로컬에서는 skip, CI(`CI=true`)나
`WORKER_DB_TESTS_REQUIRED=true`에서는 실패시킨다.
"""

from __future__ import annotations

import os
import pathlib
import secrets
from datetime import date

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from sejong_pipeline import collect
from sejong_pipeline.collect import SourceSpec, env_flag
from sejong_pipeline.sources.base import NoticeRef, RawNotice

DDL = pathlib.Path(__file__).parents[1] / "sql/collection_runs.sql"
ADMIN_URL = os.environ.get("WORKER_TEST_ADMIN_URL", "dbname=postgres")
DB_PREFIX = "sejong_scholarship_worker_test_"
REQUIRED = env_flag(os.environ.get("CI")) or env_flag(os.environ.get("WORKER_DB_TESTS_REQUIRED"))


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    def refuse(self, request):
        raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture(autouse=True)
def _no_attachment_env(monkeypatch):
    monkeypatch.delenv("SEJONG_ATTACHMENTS_ENABLED", raising=False)


@pytest.fixture(scope="session")
def database_url():
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        if REQUIRED:
            pytest.fail(f"워커 DB 테스트에 PostgreSQL이 필요하다: {e}")
        pytest.skip(f"PostgreSQL 없음 — 워커 DB 테스트 생략: {e}")
    name = DB_PREFIX + secrets.token_hex(4)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_conninfo(ADMIN_URL, dbname=name)
    try:
        with psycopg.connect(url, autocommit=True) as c:
            c.execute(DDL.read_text(encoding="utf-8"))
        yield url
    finally:
        assert name.startswith(DB_PREFIX)
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
            sql.Identifier(name)))
        admin.close()


@pytest.fixture
def connect(database_url):
    opened: list[psycopg.Connection] = []

    def _connect(**kw) -> psycopg.Connection:
        kw.setdefault("autocommit", True)
        c = psycopg.connect(database_url, **kw)
        opened.append(c)
        return c

    yield _connect
    for c in opened:
        c.close()


@pytest.fixture
def conn(connect):
    c = connect()
    # 임시 테스트 DB 안에서만 테스트 사이 데이터를 비운다
    c.execute("DELETE FROM collection_runs")
    c.execute("DELETE FROM collection_schedules")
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
