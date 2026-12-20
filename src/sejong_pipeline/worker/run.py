"""가져간 실행 1건을 `run_collection()`으로 돌리고 진행·결과를 `collection_runs`에 기록한다.

- 저장소: `store`(워커가 켠 DB 저장소)가 있으면 수집 결과를 거기에, 없으면 파일 저장소에 쓴다.
- 옵션: 행의 `options`(camelCase) → `CollectOptions`. 첨부는 요청(`attachments`) AND 워커 환경
  `SEJONG_ATTACHMENTS_ENABLED` 둘 다 참일 때만 (ADR-009).
- 진행: 수집기 이벤트마다 `progress`를 고치되 DB 쓰기는 최소 2초 간격으로 묶는다. heartbeat는
  진행이 없어도 15초마다 (계약: 최소 30초마다).
- 취소: `should_cancel`이 불릴 때 `cancel_requested`를 최대 1초에 한 번 조회. 워커 종료(Ctrl+C)도
  같은 경로로 멈춘다.
- 로그: `log`(`RunLogWriter`)가 있으면 수집기 이벤트를 CLI가 콘솔에 찍는 문구 그대로 `run_logs`에도 쓴다
  (시작 줄 여러 줄·`[new] …`·경고·오류·끝 줄).
- 끝: `succeeded`·`failed`·`cancelled`, `finished_at`, `result`(RunResult, snake_case 키), 실패 시
  `error` 한 줄.
"""

from __future__ import annotations

import os
import pathlib
import time
from collections.abc import Callable, Mapping
from datetime import date

import psycopg

from sejong_pipeline.collect import (
    ATTACHMENTS_ENV,
    DEFAULT_DATA_DIR,
    SOURCES,
    CollectOptions,
    ProgressEvent,
    RunResult,
    env_flag,
    run_collection,
)
from sejong_pipeline.sources.kosaf_api import KEY_ENV
from sejong_pipeline.store import NoticeStore
from sejong_pipeline.worker.db import Run, finish_run, read_cancel, write_progress
from sejong_pipeline.worker.logs import RunLogWriter

PROGRESS_MIN_INTERVAL = 2.0
HEARTBEAT_INTERVAL = 15.0
CANCEL_CHECK_INTERVAL = 1.0
RESULT_KEYS = ("counts", "listed", "warnings", "errors", "attachments_enabled", "cancelled",
               "dry_run")
STOPPED_BY_WORKER = "워커 종료로 취소 (Ctrl+C)"
KILLED_BY_WORKER = "워커 강제 종료로 중단"

Clock = Callable[[], float]


def collect_source_key(db_source: str) -> str:
    """DB 출처 키(`sejong_board`) → 수집기 출처 키(`sejong-board`)."""
    return db_source.replace("_", "-")


def one_line(text: str, limit: int = 500) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def to_collect_options(options: Mapping, *, env: Mapping[str, str],
                       data_dir: pathlib.Path = DEFAULT_DATA_DIR,
                       should_cancel: Callable[[], bool] | None = None,
                       store: NoticeStore | None = None) -> CollectOptions:
    """`{maxPages?, since?, onlyNew?, attachments?}` → `CollectOptions`. 형식이 틀리면 ValueError."""
    max_pages = options.get("maxPages")
    if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
        raise ValueError(f"maxPages는 1 이상의 정수여야 한다: {max_pages!r}")
    since = options.get("since")
    if since is not None:
        if not isinstance(since, str):
            raise ValueError(f"since는 YYYY-MM-DD 문자열이어야 한다: {since!r}")
        try:
            since = date.fromisoformat(since)
        except ValueError:
            raise ValueError(f"since는 YYYY-MM-DD 형식이어야 한다: {since!r}") from None
        if len(options["since"]) != 10:
            raise ValueError(f"since는 YYYY-MM-DD 형식이어야 한다: {options['since']!r}")
    for key in ("onlyNew", "attachments"):
        if options.get(key) is not None and not isinstance(options[key], bool):
            raise ValueError(f"{key}는 true/false여야 한다: {options[key]!r}")
    requested = options.get("attachments") is True
    return CollectOptions(
        since=since, max_pages=max_pages, only_new=options.get("onlyNew") is True,
        attachments_enabled=requested and env_flag(env.get(ATTACHMENTS_ENV)),
        should_cancel=should_cancel, data_dir=pathlib.Path(data_dir), store=store,
        service_key=env.get(KEY_ENV) or None,
    )


class RunReporter:
    """수집기 이벤트 → `progress`·`heartbeat_at` 쓰기, `cancel_requested` 조회 (둘 다 간격 제한)."""

    def __init__(self, conn: psycopg.Connection, run_id, *, clock: Clock = time.monotonic,
                 progress_interval: float = PROGRESS_MIN_INTERVAL,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL,
                 cancel_interval: float = CANCEL_CHECK_INTERVAL,
                 on_tick: Callable[[], None] | None = None):
        self.conn, self.run_id, self.clock = conn, run_id, clock
        self.progress_interval = progress_interval
        self.heartbeat_interval = heartbeat_interval
        self.cancel_interval = cancel_interval
        self.on_tick = on_tick
        self.progress: dict = {"phase": "listing", "listed": 0, "processed": 0}
        self.writes = 0
        self.cancel_checks = 0
        self.cancel_seen = False
        self._dirty = False
        self._last_write: float | None = None
        self._last_cancel: float | None = None

    # ---------- 진행 ----------

    def on_event(self, event: ProgressEvent) -> None:
        p = self.progress
        if event.kind == "listed":
            p["listed"] += 1
            p["current"] = one_line(event.message, 200)
        elif event.kind in ("notice", "error") and event.source_id is not None:
            p["phase"] = "fetching"
            p["listed"] += 1
            p["processed"] += 1
            p["current"] = one_line(event.message, 200)
        elif event.kind not in ("start", "finish"):
            return
        self._dirty = True
        self._flush(force=self._last_write is None)

    def _flush(self, *, force: bool = False) -> None:
        now = self.clock()
        since = None if self._last_write is None else now - self._last_write
        if force or (self._dirty and (since is None or since >= self.progress_interval)):
            write_progress(self.conn, self.run_id, dict(self.progress))
        elif since is not None and since >= self.heartbeat_interval:
            write_progress(self.conn, self.run_id, None)
        else:
            return
        self._dirty = False
        self._last_write = now
        self.writes += 1

    def tick(self) -> None:
        """밀린 진행·heartbeat를 간격이 되면 쓴다."""
        self._flush()

    # ---------- 취소 ----------

    def should_cancel(self) -> bool:
        self.tick()
        if self.on_tick is not None:
            self.on_tick()
        if self.cancel_seen:
            return True
        now = self.clock()
        if self._last_cancel is None or now - self._last_cancel >= self.cancel_interval:
            self._last_cancel = now
            self.cancel_checks += 1
            self.cancel_seen = read_cancel(self.conn, self.run_id)
        return self.cancel_seen


def log_event(log: RunLogWriter, event: ProgressEvent) -> None:
    """수집기 이벤트 → 로그 줄. 문구와 접두어는 수집 CLI(`_print_event`)와 같다."""
    if event.kind == "finish":
        log.write("info", "결과: " + event.message, final=True)
    elif event.kind == "start":
        for line in event.message.splitlines():
            log.info(line)
    elif event.kind == "warning":
        log.warning("경고: " + event.message)
    elif event.kind == "error":
        log.error("오류: " + event.message)
    else:
        log.info(event.message)


def result_json(result: RunResult) -> dict:
    d = result.to_dict()
    return {k: d[k] for k in RESULT_KEYS}


def _status_for(result: RunResult) -> tuple[str, str | None]:
    if result.cancelled:
        return "cancelled", None
    listing = [e for e in result.errors if e.get("source_id") is None]
    if listing:  # 목록 자체를 못 받음 → 이번 실행 실패
        return "failed", one_line(listing[0]["error"])
    return "succeeded", None


def execute_run(conn: psycopg.Connection, run: Run, *, worker_id: str,
                data_dir: pathlib.Path = DEFAULT_DATA_DIR, env: Mapping[str, str] | None = None,
                clock: Clock = time.monotonic, stop_requested: Callable[[], bool] | None = None,
                on_tick: Callable[[], None] | None = None,
                store: NoticeStore | None = None,
                collect: Callable[..., RunResult] = run_collection,
                log: RunLogWriter | None = None) -> str:
    """실행 1건을 끝까지 돌리고 최종 상태를 돌려준다. KeyboardInterrupt는 기록 후 다시 올린다."""
    env = os.environ if env is None else env
    stop = stop_requested or (lambda: False)
    reporter = RunReporter(conn, run.id, clock=clock, on_tick=on_tick)

    def should_cancel() -> bool:
        return stop() or reporter.should_cancel()

    def finish(status: str, result: dict | None, error: str | None) -> str:
        if log is not None and error is not None and result is None:
            log.write("error", f"오류: {error}", final=True)
        finish_run(conn, run.id, worker_id=worker_id, status=status, result=result,
                   error=error, progress=reporter.progress)
        return status

    key = collect_source_key(run.source)
    if key not in SOURCES:
        return finish("failed", None, f"알 수 없는 출처: {run.source}")
    try:
        options = to_collect_options(run.options, env=env, data_dir=data_dir,
                                     should_cancel=should_cancel, store=store)
    except ValueError as e:
        return finish("failed", None, one_line(f"옵션 오류: {e}"))

    try:
        def on_event(event: ProgressEvent) -> None:
            reporter.on_event(event)
            if log is not None:
                log_event(log, event)

        result = collect(key, options, progress=on_event)
    except KeyboardInterrupt:
        finish("cancelled", None, KILLED_BY_WORKER)
        raise
    except Exception as e:  # noqa: BLE001 — 어떤 실패든 행에 기록하고 워커는 계속 돈다
        return finish("failed", None, one_line(f"{type(e).__name__}: {e}"))

    status, error = _status_for(result)
    if status == "cancelled" and stop() and not reporter.cancel_seen:
        error = STOPPED_BY_WORKER
    return finish(status, result_json(result), error)
