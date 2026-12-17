"""요청 간격을 강제하는 단순 HTTP GET (정답셋 원문 수집용).

- 모든 요청 사이 `MIN_INTERVAL`초 이상 (세종대 robots.txt `Crawl-delay: 10`).
  마지막 요청 시각을 로그 파일에 남겨 프로세스를 다시 띄워도 간격이 유지된다.
- 첨부파일 경로(`/_attach/`, `mode=download`)는 요청하지 않는다 (ADR-009).
- 받은 내용은 바이트로만 돌려준다. 실행하지 않는다.
"""

import pathlib
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from itertools import pairwise

MIN_INTERVAL = 10.5
USER_AGENT = "sejong-scholarship-goldset/0.1 (academic project; polite crawler)"
FORBIDDEN = ("/_attach/", "mode=download")


class PoliteFetcher:
    def __init__(self, log_path: pathlib.Path, min_interval: float = MIN_INTERVAL):
        self.log_path = log_path
        self.min_interval = min_interval
        self._last_mono: float | None = None  # 같은 프로세스 안에서는 시계 보정에 영향받지 않는 단조 시계로도 잰다
        log_path.parent.mkdir(parents=True, exist_ok=True)

    def _last_request_time(self) -> float | None:
        if not self.log_path.exists():
            return None
        lines = self.log_path.read_text(encoding="utf-8").strip().splitlines()
        return float(lines[-1].split("\t", 1)[0]) if lines else None

    def get(self, url: str, form: dict | None = None) -> bytes:
        """GET (form이 있으면 application/x-www-form-urlencoded POST)."""
        if any(f in url for f in FORBIDDEN):
            raise ValueError(f"첨부파일 경로는 요청하지 않는다: {url}")
        waits = [0.0]
        last = self._last_request_time()
        if last is not None:
            waits.append(self.min_interval - (time.time() - last))
        if self._last_mono is not None:
            waits.append(self.min_interval - (time.monotonic() - self._last_mono))
        if max(waits) > 0:
            time.sleep(max(waits))
        started = time.time()
        self._last_mono = time.monotonic()
        status = "error"
        try:
            body = urllib.parse.urlencode(form).encode() if form is not None else None
            req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                status = str(resp.status)
                return resp.read()
        finally:
            stamp = datetime.fromtimestamp(started, UTC).isoformat()
            with self.log_path.open("a", encoding="utf-8") as f:
                method = "POST" if form is not None else "GET"
                f.write(f"{started:.3f}\t{stamp}\t{status}\t{method} {url}\n")


def check_intervals(log_path: pathlib.Path, min_interval: float = 10.0) -> tuple[int, float | None]:
    """로그의 요청 수와 가장 짧은 요청 간격(초)."""
    times = [float(line.split("\t", 1)[0])
             for line in log_path.read_text(encoding="utf-8").splitlines() if line]
    gaps = [b - a for a, b in pairwise(times)]
    return len(times), (min(gaps) if gaps else None)
