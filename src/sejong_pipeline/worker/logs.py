"""실행 로그 `run_logs` 쓰기 (수집·구조화 공용, 계약 ADR-012). 테이블은 BE 마이그레이션이 만든다 (ADR-004).

- 줄마다 최대 500자(넘으면 `…`), 실행당 최대 5,000줄. 한도에 닿으면 `warn` 한 줄을 쓰고 더는 쓰지 않는다
  (마지막 한 줄 자리는 끝 줄용으로 남겨 둔다).
- 비밀값(API 키·DB 비밀번호·인증키)은 줄에 쓰기 전에 가린다.
- 로그 쓰기 실패(테이블 없음 등)는 실행을 멈추지 않는다 — 한 번 알리고 그 실행의 로그만 끈다.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping

import psycopg
from psycopg.conninfo import conninfo_to_dict

MAX_LINE_CHARS = 500
MAX_LINES = 5000
CUTOFF_MESSAGE = "로그가 5,000줄을 넘어 이후는 생략"
MASK = "***"
SECRET_ENV_KEYS = ("ANTHROPIC_API_KEY", "DATA_GO_KR_SERVICE_KEY")
_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")
_MIN_SECRET_LEN = 6


def secret_values(env: Mapping[str, str]) -> list[str]:
    """환경에서 로그에 나오면 안 되는 값들 (키·인증키·DB URL과 그 비밀번호)."""
    found: list[str] = []
    for key in SECRET_ENV_KEYS:
        if env.get(key):
            found.append(env[key])
    url = env.get("DATABASE_URL")
    if url:
        found.append(url)
        try:
            password = conninfo_to_dict(url).get("password")
        except psycopg.ProgrammingError:
            password = None
        if password:
            found.append(str(password))
    return [s for s in found if len(s) >= _MIN_SECRET_LEN]


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(s, MASK)
    return _KEY_PATTERN.sub(MASK, text)


def one_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def tables_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass('run_logs') IS NOT NULL").fetchone()
    return bool(row[0])


class RunLogWriter:
    """실행 1건의 로그 줄을 `run_logs`에 쓴다. 스레드마다 자기 연결로 하나씩 만든다."""

    def __init__(self, conn: psycopg.Connection, run_kind: str, run_id, *,
                 secrets: Iterable[str] = (), max_lines: int = MAX_LINES):
        if run_kind not in ("collection", "structuring"):
            raise ValueError(f"알 수 없는 run_kind: {run_kind}")
        self.conn, self.run_kind, self.run_id = conn, run_kind, run_id
        self.secrets = list(secrets)
        self.max_lines = max_lines
        self.seq = 0
        self.truncated = False
        self.disabled = False

    def resume(self) -> RunLogWriter:
        """이미 쓴 줄 뒤에서 이어 쓴다 (구조화는 계산·실행이 서로 다른 순간에 같은 실행 로그에 쓴다)."""
        row = self.conn.execute(
            "SELECT coalesce(max(seq), 0) FROM run_logs WHERE run_kind = %s AND run_id = %s",
            (self.run_kind, self.run_id)).fetchone()
        self.seq = int(row[0])
        return self

    def _insert(self, level: str, message: str) -> None:
        self.seq += 1
        self.conn.execute(
            "INSERT INTO run_logs (run_kind, run_id, seq, level, message) VALUES (%s, %s, %s, %s, %s)",
            (self.run_kind, self.run_id, self.seq, level, message))

    def write(self, level: str, message: str, *, final: bool = False) -> None:
        """`final=True`는 끝 줄 — 한도 직전에 남겨 둔 자리를 쓴다."""
        if self.disabled or (self.truncated and not final):
            return
        if level not in ("info", "warn", "error"):
            raise ValueError(f"알 수 없는 level: {level}")
        text = one_line(redact(str(message), self.secrets))
        if not text:
            return
        try:
            if final:
                if self.seq < self.max_lines:
                    self._insert(level, text)
                return
            if self.seq >= self.max_lines - 2:  # 이번 줄이 끝 줄 자리를 침범한다 → 생략 표시
                self.truncated = True
                self._insert("warn", CUTOFF_MESSAGE)
                return
            self._insert(level, text)
        except psycopg.Error as e:
            self.disabled = True
            print(f"run_logs 쓰기 실패 — 이 실행의 로그를 끈다: {one_line(redact(str(e), self.secrets), 200)}",
                  file=sys.stderr, flush=True)

    def info(self, message: str) -> None:
        self.write("info", message)

    def warning(self, message: str) -> None:
        self.write("warn", message)

    def error(self, message: str) -> None:
        self.write("error", message)
