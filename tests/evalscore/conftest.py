"""구조화 테스트 공용: 실제 Anthropic API·네트워크는 절대 부르지 않는다 (LLM_MOCK 강제)."""

import httpx
import pytest


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch, tmp_path):
    def refuse(self, request):
        raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)  # api.anthropic.com 포함
    monkeypatch.setenv("LLM_MOCK", "true")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)  # CLI가 읽는 `.env`·`data/`는 빈 폴더 기준


@pytest.fixture(autouse=True)
def _no_anthropic_client(monkeypatch):
    """SDK는 자체 HTTP 계층을 쓸 수 있으므로 실제 클라이언트 생성 자체를 막는다."""
    import anthropic

    def refuse(*a, **k):
        raise AssertionError("테스트에서 실제 Anthropic 클라이언트 생성")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)
    monkeypatch.setattr(anthropic, "AsyncAnthropic", refuse)
