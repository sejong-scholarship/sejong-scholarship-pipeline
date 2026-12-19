"""DB 테스트 공용: 임시 PostgreSQL DB (워커·저장소 테스트).

`WORKER_TEST_ADMIN_URL`(기본 로컬 소켓의 `postgres` DB)에 접속해 `sejong_scholarship_worker_test_
<랜덤>` DB를 만들고, `tests/sql/`의 BE 마이그레이션 사본(`collection_runs.sql` → `notices.sql` → `structuring_runs.sql`)을
적용한 뒤 세션이 끝나면 그 DB만 지운다. 개발 DB·BE 테스트 DB는 건드리지 않는다.
PostgreSQL에 접속할 수 없으면 로컬에서는 skip, CI(`CI=true`)나 `WORKER_DB_TESTS_REQUIRED=true`에서는
실패시킨다.
"""

import os
import pathlib
import secrets

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from sejong_pipeline.collect import env_flag

SQL_DIR = pathlib.Path(__file__).parent / "sql"
DDL_FILES = ("collection_runs.sql", "notices.sql", "structuring_runs.sql")  # notices는 collection_schedules 시드를 쓴다
ADMIN_URL = os.environ.get("WORKER_TEST_ADMIN_URL", "dbname=postgres")
DB_PREFIX = "sejong_scholarship_worker_test_"
REQUIRED = env_flag(os.environ.get("CI")) or env_flag(os.environ.get("WORKER_DB_TESTS_REQUIRED"))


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
            for name_ in DDL_FILES:
                c.execute((SQL_DIR / name_).read_text(encoding="utf-8"))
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


# --- 전역 네트워크·LLM 가드: 모든 테스트에 자동 적용 (하위 폴더 conftest에서 따로 막지 않는다) ---

def _refuse_transport(self, request):
    raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")


async def _refuse_async_transport(self, request):
    raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """`httpx`·`httpx2`(anthropic SDK가 쓴다)의 실제 전송을 막는다. `MockTransport`는 영향 없다."""
    import httpx

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse_transport)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _refuse_async_transport)
    try:
        import httpx2
    except ImportError:  # pragma: no cover
        return
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _refuse_transport)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _refuse_async_transport)


@pytest.fixture(autouse=True)
def _no_anthropic_client(monkeypatch):
    """실제 Anthropic 클라이언트 생성 자체를 막는다 (SDK는 자체 HTTP 계층을 쓴다)."""
    import anthropic

    def refuse(*a, **k):
        raise AssertionError("테스트에서 실제 Anthropic 클라이언트 생성")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)
    monkeypatch.setattr(anthropic, "AsyncAnthropic", refuse)
