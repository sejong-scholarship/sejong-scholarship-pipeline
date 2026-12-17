"""한국장학재단 테스트 공용: 네트워크 차단, 인증키·DB 환경 격리."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY", raising=False)  # CLI가 .env 값을 남기지 않는지 본다
