"""예의 있는 HTTP 클라이언트 (수집기 전용).

- 호스트별 최소 요청 간격 강제 (세종대 10초; robots.txt `Crawl-delay`가 더 크면 그 값).
  같은 프로세스 안에서는 단조 시계로, 프로세스를 다시 띄워도 요청 로그의 마지막 시각으로 잰다.
- 자체 User-Agent. 다른 UA로 바꿔 robots.txt를 우회하지 않는다.
- robots.txt를 호스트마다 먼저 받아 경로 허용 여부를 확인한다. 금지 경로는 요청하지 않는다.
  예외는 `override_robots=True` (첨부파일 스위치가 켜진 경우만, ADR-009) — 경고 로그를 남긴다.
- 재시도는 5xx만, 지수 백오프, 최대 2회.
- `allowed_hosts`를 주면 그 호스트(https)에만 요청한다. 수집기는 세종대 호스트만 허용한다.
- `should_cancel`을 주면 요청마다·기다리는 도중(1초 이하 간격)에 확인해 `CollectionCancelled`.
"""

from __future__ import annotations

import logging
import pathlib
import time
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Self

import httpx

from sejong_pipeline.robots import RobotsRules

log = logging.getLogger(__name__)

REPO_URL = "https://github.com/sejong-scholarship/sejong-scholarship-pipeline"
SEJONG_HOST = "www.sejong.ac.kr"
DEFAULT_MIN_INTERVALS = {SEJONG_HOST: 10.0}


def user_agent() -> str:
    try:
        ver = version("sejong-pipeline")
    except PackageNotFoundError:  # pragma: no cover
        ver = "0.0.0"
    return f"sejong-scholarship-collector/{ver} (+{REPO_URL})"


class RobotsDisallowed(Exception):
    """robots.txt가 금지한 경로."""


class RetryableStatusError(Exception):
    """재시도 후에도 5xx."""


class TooLarge(ValueError):
    pass


class HostNotAllowed(ValueError):
    """허용 목록 밖의 호스트 또는 https가 아닌 URL."""


class CollectionCancelled(Exception):
    """`should_cancel()`이 참이 되어 요청을 멈춤."""


CANCEL_POLL_SECONDS = 1.0


class PoliteClient:
    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        min_intervals: dict[str, float] | None = None,
        default_interval: float = 1.0,
        max_retries: int = 2,
        backoff_base: float = 10.0,
        timeout: float = 30.0,
        request_log: pathlib.Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        ua: str | None = None,
        allowed_hosts: set[str] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ):
        self.user_agent = ua or user_agent()
        self.min_intervals = dict(DEFAULT_MIN_INTERVALS if min_intervals is None else min_intervals)
        self.default_interval = default_interval
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.request_log = request_log
        self.allowed_hosts = set(allowed_hosts) if allowed_hosts is not None else None
        self.should_cancel = should_cancel
        self._clock, self._wall, self._sleep = clock, wall, sleep
        self._last_mono: dict[str, float] = {}
        self._robots: dict[str, RobotsRules] = {}
        self._http = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False,
                                  headers={"User-Agent": self.user_agent})
        if request_log is not None:
            request_log.parent.mkdir(parents=True, exist_ok=True)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- 간격 ----------

    def interval_for(self, host: str) -> float:
        base = self.min_intervals.get(host, self.default_interval)
        rules = self._robots.get(host)
        delay = rules.crawl_delay if rules and rules.crawl_delay else 0.0
        return max(base, delay)

    def _last_logged_wall(self, host: str) -> float | None:
        if self.request_log is None or not self.request_log.exists():
            return None
        last = None
        for line in self.request_log.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[2] == host:
                last = float(parts[0])
        return last

    def _check_cancel(self) -> None:
        if self.should_cancel is not None and self.should_cancel():
            raise CollectionCancelled("취소 요청")

    def _pause(self, seconds: float) -> None:
        """`seconds`초 쉰다. 취소 확인이 있으면 조각내어 자며 확인한다."""
        if self.should_cancel is None:
            self._sleep(seconds)
            return
        left = seconds
        while left > 0:
            self._check_cancel()
            step = min(CANCEL_POLL_SECONDS, left)
            self._sleep(step)
            left -= step
        self._check_cancel()

    def _wait(self, host: str) -> None:
        interval = self.interval_for(host)
        waits = [0.0]
        if host in self._last_mono:
            waits.append(interval - (self._clock() - self._last_mono[host]))
        logged = self._last_logged_wall(host)
        if logged is not None:
            waits.append(interval - (self._wall() - logged))
        if max(waits) > 0:
            self._pause(max(waits))

    def _log(self, started: float, host: str, status: str, url: str) -> None:
        if self.request_log is None:
            return
        stamp = datetime.fromtimestamp(started, UTC).isoformat()
        with self.request_log.open("a", encoding="utf-8") as f:
            f.write(f"{started:.3f}\t{stamp}\t{host}\t{status}\tGET {url}\n")

    # ---------- 요청 ----------

    def _send_once(self, url: httpx.URL, max_bytes: int | None,
                   headers: dict[str, str] | None = None) -> httpx.Response:
        host = url.host
        self._check_cancel()
        self._wait(host)
        started = self._wall()
        self._last_mono[host] = self._clock()
        status = "error"
        try:
            with self._http.stream("GET", url, headers=headers) as resp:
                status = str(resp.status_code)
                length = resp.headers.get("content-length")
                if max_bytes is not None and length and int(length) > max_bytes:
                    raise TooLarge(f"too_large: Content-Length {length} > {max_bytes}")
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise TooLarge(f"too_large: {size} > {max_bytes} bytes")
                    chunks.append(chunk)
                headers = [(k, v) for k, v in resp.headers.multi_items()
                           if k.lower() not in ("content-encoding", "content-length",
                                                "transfer-encoding")]
                return httpx.Response(resp.status_code, headers=headers,
                                      content=b"".join(chunks), request=resp.request)
        finally:
            self._log(started, host, status, str(url))

    def _send(self, url: httpx.URL, max_bytes: int | None,
              headers: dict[str, str] | None = None) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            resp = self._send_once(url, max_bytes, headers)
            if resp.status_code < 500:
                return resp
            if attempt < self.max_retries:
                backoff = self.backoff_base * 2 ** attempt
                log.warning("HTTP %s %s — %.0f초 뒤 재시도 (%d/%d)", resp.status_code, url,
                            backoff, attempt + 1, self.max_retries)
                self._pause(backoff)
        raise RetryableStatusError(f"HTTP {resp.status_code} {url} (재시도 {self.max_retries}회)")

    def robots_for(self, url: httpx.URL) -> RobotsRules:
        host = url.host
        if host not in self._robots:
            robots_url = url.copy_with(path="/robots.txt", query=None, fragment=None)
            try:
                resp = self._send(robots_url, max_bytes=512_000)
            except (RetryableStatusError, httpx.HTTPError) as e:
                log.warning("robots.txt를 받지 못해 %s 전체를 금지로 본다: %s", host, e)
                rules = RobotsRules.disallow_all()
            else:
                if resp.status_code == 200:
                    rules = RobotsRules.parse(resp.text, self.user_agent)
                elif 400 <= resp.status_code < 500:  # robots.txt 없음 → 모두 허용 (RFC 9309)
                    rules = RobotsRules.allow_all()
                else:  # 3xx 등: 리다이렉트를 따르지 않으므로 확인 불가 → 모두 금지
                    log.warning("robots.txt 응답 %s — %s 전체를 금지로 본다", resp.status_code, host)
                    rules = RobotsRules.disallow_all()
            self._robots[host] = rules
        return self._robots[host]

    def get(self, url: str, *, override_robots: bool = False,
            max_bytes: int | None = None,
            headers: dict[str, str] | None = None) -> httpx.Response:
        """GET. `headers`는 이 요청에만 붙는다 (인증 헤더 등 — 요청 로그에는 URL만 남는다). 4xx는 `httpx.HTTPStatusError`, 5xx는 재시도 후 `RetryableStatusError`."""
        u = httpx.URL(url)
        if self.allowed_hosts is not None and (u.scheme != "https"
                                               or u.host not in self.allowed_hosts):
            raise HostNotAllowed(f"허용하지 않은 호스트: {url}")
        rules = self.robots_for(u)
        path = u.raw_path.decode("ascii", "replace")
        if not rules.can_fetch(path):
            if not override_robots:
                raise RobotsDisallowed(f"robots.txt 금지 경로: {url}")
            log.warning("robots.txt 금지 경로를 요청한다 (ADR-009 첨부파일 스위치 켜짐): %s", url)
        resp = self._send(u, max_bytes, headers)
        resp.raise_for_status()
        return resp
