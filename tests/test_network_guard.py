"""최상위 conftest의 전역 가드: httpx·httpx2 실제 전송과 Anthropic 클라이언트 생성 차단."""

import httpx
import httpx2
import pytest


@pytest.mark.parametrize("lib", [httpx, httpx2])
def test_real_transport_is_blocked_but_mock_transport_works(lib):
    with pytest.raises(AssertionError, match="실제 네트워크"):
        lib.Client().get("https://api.anthropic.com/v1/messages")
    mock = lib.Client(transport=lib.MockTransport(lambda req: lib.Response(200, text="ok")))
    assert mock.get("https://example.com").text == "ok"


def test_anthropic_client_creation_is_blocked():
    import anthropic

    with pytest.raises(AssertionError, match="Anthropic 클라이언트"):
        anthropic.Anthropic(api_key="x")
