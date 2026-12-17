"""robots.txt 해석과 예의 있는 HTTP 클라이언트 (네트워크 없음: httpx.MockTransport)."""

import logging

import httpx
import pytest

from sejong_pipeline.http_client import (
    CollectionCancelled,
    HostNotAllowed,
    PoliteClient,
    RetryableStatusError,
    RobotsDisallowed,
    user_agent,
)
from sejong_pipeline.robots import RobotsRules

SEJONG_ROBOTS = """User-agent: *
Crawl-delay: 10
Disallow: /_attach/
Disallow: /*mode=download
Disallow: /kor/intro/qna1.do*mode=view
Allow: /kor/college/undeclared-major-type1.do

User-agent: ClaudeBot
Disallow: /

User-agent: Yeti
Allow: /
Disallow: /kor/intro/qna1.do*mode=view
"""

UA = user_agent()


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.slept: list[float] = []

    def monotonic(self):
        return self.now

    def time(self):
        return self.now + 1_700_000_000

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def test_user_agent_format():
    assert UA.startswith("sejong-scholarship-collector/")
    assert "(+https://github.com/sejong-scholarship/sejong-scholarship-pipeline)" in UA


@pytest.mark.parametrize("path, allowed", [
    ("/kor/intro/notice7.do?mode=list&articleLimit=10&article.offset=0", True),
    ("/kor/intro/notice7.do?mode=view&articleNo=896512", True),
    ("/kor/intro/notice7.do?mode=download&articleNo=896512&attachNo=1", False),
    ("/_attach/file/2026/a.pdf", False),
    ("/kor/intro/qna1.do?mode=view&articleNo=1", False),
    ("/kor/intro/qna1.do?mode=list", True),
])
def test_robots_star_group(path, allowed):
    rules = RobotsRules.parse(SEJONG_ROBOTS, UA)
    assert rules.can_fetch(path) is allowed
    assert rules.crawl_delay == 10


def test_robots_specific_agent_and_longest_match():
    assert not RobotsRules.parse(SEJONG_ROBOTS, "ClaudeBot/1.0").can_fetch("/kor/")
    rules = RobotsRules.parse("User-agent: *\nDisallow: /a\nAllow: /a/b$\n", UA)
    assert rules.can_fetch("/a/b")
    assert not rules.can_fetch("/a/bc")
    assert RobotsRules.parse("", UA).can_fetch("/anything")


def _client(handler, clock=None, **kw):
    clock = clock or FakeClock()
    transport = httpx.MockTransport(handler)
    return PoliteClient(transport=transport, clock=clock.monotonic, wall=clock.time,
                        sleep=clock.sleep, **kw), clock


def _site(pages: dict[str, httpx.Response], seen: list[httpx.Request]):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=SEJONG_ROBOTS)
        key = req.url.raw_path.decode()
        return pages.get(key, httpx.Response(404))
    return handler


def test_interval_enforced_per_host_and_robots_first():
    seen: list[httpx.Request] = []
    pages = {"/a": httpx.Response(200, text="A"), "/b": httpx.Response(200, text="B")}
    client, clock = _client(_site(pages, seen), min_intervals={"www.sejong.ac.kr": 10.0})
    assert client.get("https://www.sejong.ac.kr/a").text == "A"
    assert client.get("https://www.sejong.ac.kr/b").text == "B"
    assert [r.url.path for r in seen] == ["/robots.txt", "/a", "/b"]
    assert all(r.headers["user-agent"] == UA for r in seen)
    assert sum(clock.slept) >= 20  # robots → a → b, 각 10초 이상


def test_crawl_delay_raises_interval_above_configured():
    seen: list[httpx.Request] = []
    client, clock = _client(_site({"/a": httpx.Response(200)}, seen), default_interval=1.0)
    client.get("https://www.sejong.ac.kr/a")
    assert clock.slept and max(clock.slept) >= 10  # robots Crawl-delay: 10


def test_robots_disallowed_raises_without_request():
    seen: list[httpx.Request] = []
    client, _ = _client(_site({}, seen))
    with pytest.raises(RobotsDisallowed):
        client.get("https://www.sejong.ac.kr/kor/intro/notice7.do?mode=download&articleNo=1")
    assert [r.url.path for r in seen] == ["/robots.txt"]


def test_robots_override_logs_warning(caplog):
    seen: list[httpx.Request] = []
    path = "/kor/intro/notice7.do?mode=download&articleNo=1&attachNo=2"
    client, _ = _client(_site({path: httpx.Response(200, content=b"%PDF-")}, seen))
    with caplog.at_level(logging.WARNING):
        resp = client.get("https://www.sejong.ac.kr" + path, override_robots=True)
    assert resp.content == b"%PDF-"
    assert "robots.txt" in caplog.text and "ADR-009" in caplog.text


def test_retry_only_5xx_with_backoff_max_two():
    calls = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls.append(req)
        return httpx.Response(503)

    client, clock = _client(handler, default_interval=0.0, backoff_base=5.0)
    with pytest.raises(RetryableStatusError):
        client.get("https://example.com/x")
    assert len(calls) == 3  # 첫 요청 + 재시도 2회
    assert 5.0 in clock.slept and 10.0 in clock.slept


def test_no_retry_on_4xx():
    calls = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls.append(req)
        return httpx.Response(404)

    client, _ = _client(handler, default_interval=0.0)
    with pytest.raises(httpx.HTTPStatusError):
        client.get("https://example.com/x")
    assert len(calls) == 1


def test_retry_then_success():
    responses = iter([httpx.Response(500), httpx.Response(200, text="ok")])

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return next(responses)

    client, _ = _client(handler, default_interval=0.0)
    assert client.get("https://example.com/x").text == "ok"


def test_robots_5xx_means_disallow_all():
    def handler(req):
        return httpx.Response(503)

    client, _ = _client(handler, default_interval=0.0)
    with pytest.raises(RobotsDisallowed):
        client.get("https://example.com/x")


def test_request_log_keeps_interval_across_processes(tmp_path):
    log = tmp_path / "requests.log"
    seen: list[httpx.Request] = []
    pages = {"/a": httpx.Response(200)}
    c1, clock = _client(_site(pages, seen), request_log=log)
    c1.get("https://www.sejong.ac.kr/a")
    # 새 프로세스(새 단조 시계) — 로그의 마지막 요청 시각으로 간격을 지킨다
    clock2 = FakeClock(start=5.0)
    clock2.time = lambda: clock.time() + 1  # 벽시계로는 1초 뒤
    c2, _ = _client(_site(pages, seen), clock=clock2, request_log=log)
    c2.get("https://www.sejong.ac.kr/a")
    assert clock2.slept and clock2.slept[0] >= 9
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and "www.sejong.ac.kr" in lines[-1]


def test_max_bytes_limit():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=b"x" * 2000)

    client, _ = _client(handler, default_interval=0.0)
    with pytest.raises(ValueError, match="too_large"):
        client.get("https://example.com/x", max_bytes=1000)
    assert len(client.get("https://example.com/x", max_bytes=5000).content) == 2000


def test_robots_redirect_means_disallow_all():
    """robots.txt가 3xx면(리다이렉트를 따르지 않으므로) 허용으로 보지 않는다."""
    calls = []

    def handler(req):
        calls.append(req)
        if req.url.path == "/robots.txt":
            return httpx.Response(302, headers={"location": "https://elsewhere.example/robots"})
        return httpx.Response(200)

    client, _ = _client(handler, default_interval=0.0)
    with pytest.raises(RobotsDisallowed):
        client.get("https://example.com/x")
    assert [r.url.path for r in calls] == ["/robots.txt"]


def test_allowed_hosts_blocks_other_hosts_without_request():
    seen: list[httpx.Request] = []
    client, _ = _client(_site({"/a": httpx.Response(200)}, seen),
                        allowed_hosts={"www.sejong.ac.kr"})
    with pytest.raises(HostNotAllowed):
        client.get("https://evil.example.com/a")
    with pytest.raises(HostNotAllowed):
        client.get("http://www.sejong.ac.kr/a")  # https만
    assert seen == []
    client.get("https://www.sejong.ac.kr/a")
    assert [r.url.path for r in seen] == ["/robots.txt", "/a"]


def test_should_cancel_checked_before_each_request_and_during_wait():
    seen: list[httpx.Request] = []
    pages = {"/a": httpx.Response(200), "/b": httpx.Response(200)}
    client, clock = _client(_site(pages, seen), min_intervals={"www.sejong.ac.kr": 10.0})
    flag = {"cancel": False}
    client.should_cancel = lambda: flag["cancel"]
    client.get("https://www.sejong.ac.kr/a")
    # 기다리는 도중 취소: 10초를 1초 이하 조각으로 나눠 자며 확인한다
    original_sleep = clock.sleep

    def sleep_then_cancel(s):
        original_sleep(s)
        flag["cancel"] = True

    client._sleep = sleep_then_cancel
    with pytest.raises(CollectionCancelled):
        client.get("https://www.sejong.ac.kr/b")
    assert [r.url.path for r in seen] == ["/robots.txt", "/a"]
    assert max(clock.slept) <= 1.0
