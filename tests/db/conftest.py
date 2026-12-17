"""DB 저장소 테스트 공용: 임시 DB(`tests/conftest.py`) + 네트워크 차단."""

import httpx
import pytest

from sejong_pipeline.store_db import DbNoticeStore


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    def refuse(self, request):
        raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # CLI가 읽는 `.env`는 빈 폴더 기준
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY", raising=False)  # CLI가 .env 값을 남기지 않는지 본다


@pytest.fixture
def conn(connect):
    c = connect()
    c.execute("DELETE FROM scholarship_records")  # notices.current_record_id는 SET NULL
    c.execute("DELETE FROM notices")
    return c


@pytest.fixture
def store(conn) -> DbNoticeStore:
    return DbNoticeStore(conn)
