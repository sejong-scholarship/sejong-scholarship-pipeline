"""구조화 테스트 공용: LLM_MOCK 강제·환경 격리 (네트워크·Anthropic 차단은 `tests/conftest.py`)."""

import pytest


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MOCK", "true")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)  # CLI가 읽는 `.env`·`data/`는 빈 폴더 기준
