"""수집 실행 워커 — 사람이 자기 PC에서 켜 둔다 (세종대 요청은 이 PC에서 나간다).

    uv run python -m sejong_pipeline.worker            # 계속 실행 (5초마다 대기열 확인)
    uv run python -m sejong_pipeline.worker --once     # 대기열 1건만 처리하고 종료

`DATABASE_URL`(BE와 같은 개발 DB)이 필요하다. 환경변수가 없으면 `.env`에서 그 한 줄만 읽는다.
30초마다 자동 실행 시각을 확인하고 멈춘 실행(heartbeat 5분 초과)을 정리한다.
Ctrl+C 한 번: 실행 중이면 진행 중 요청 뒤 멈추고 `cancelled`로 기록한 뒤 종료.
Ctrl+C 두 번: 즉시 중단 (실행 중인 행은 `cancelled`로 기록 시도).
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import psycopg
from psycopg.conninfo import conninfo_to_dict

from sejong_pipeline.collect import ATTACHMENTS_ENV, DEFAULT_DATA_DIR, env_flag
from sejong_pipeline.collect.__main__ import read_env_value
from sejong_pipeline.sources.kosaf_api import KEY_ENV
from sejong_pipeline.store import NoticeStore
from sejong_pipeline.store_db import DbNoticeStore
from sejong_pipeline.store_db import tables_ready as tables_ready_notices
from sejong_pipeline.worker import logs as run_logs
from sejong_pipeline.worker import structuring_db
from sejong_pipeline.worker.db import claim_next_run, reap_stale_runs, tables_ready
from sejong_pipeline.worker.logs import RunLogWriter, secret_values
from sejong_pipeline.worker.run import execute_run
from sejong_pipeline.worker.schedule import enqueue_due_schedules
from sejong_pipeline.worker.structuring import (
    DEFAULT_DATA_DIR as STRUCTURING_DATA_DIR,
)
from sejong_pipeline.worker.structuring import (
    KEY_ENV as ANTHROPIC_KEY_ENV,
)
from sejong_pipeline.worker.structuring import (
    MAX_COST_ENV,
    MOCK_ENV,
    STRUCTURED_ENV,
    StructuringWorker,
    is_mock,
    max_cost_usd,
)

DB_ENV = "DATABASE_URL"
QUEUES = ("collection", "structuring")
SCHEDULE_INTERVAL = 30.0

log = logging.getLogger("sejong_pipeline.worker")


def describe_db(url: str) -> str:
    """접속 대상만 (비밀번호 제외)."""
    try:
        d = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        return "(DATABASE_URL 형식 오류)"
    host = d.get("host") or "로컬 소켓"
    port = f":{d['port']}" if d.get("port") else ""
    user = f" (사용자 {d['user']})" if d.get("user") else ""
    return f"{host}{port}/{d.get('dbname', '?')}{user}"


def worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


class StopFlag:
    """첫 SIGINT는 종료 요청(실행 중이면 취소), 두 번째는 즉시 KeyboardInterrupt."""

    def __init__(self) -> None:
        self.requested = False

    def __call__(self) -> bool:
        return self.requested

    def handle(self, signum, frame) -> None:
        if self.requested:
            raise KeyboardInterrupt
        self.requested = True
        print("\n종료 요청 — 실행 중이면 진행 중 요청 뒤 멈추고 cancelled로 기록한다 "
              "(한 번 더 누르면 즉시 중단)", flush=True)


class Worker:
    def __init__(self, conn: psycopg.Connection, *, wid: str, data_dir: pathlib.Path,
                 env: dict[str, str], stop: Callable[[], bool],
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 clock: Callable[[], float] = time.monotonic,
                 schedule_interval: float = SCHEDULE_INTERVAL,
                 store: NoticeStore | None = None, logs_enabled: bool = False):
        self.logs_enabled = logs_enabled
        self.conn, self.wid, self.data_dir, self.env = conn, wid, data_dir, env
        self.store = store
        self.stop, self.now, self.clock = stop, now, clock
        self.schedule_interval = schedule_interval
        self._last_maintain: float | None = None

    def maintain(self, *, force: bool = False) -> None:
        """멈춘 실행 정리 + 자동 실행 시각 확인 (30초에 한 번). 실행 도중에도 불린다."""
        t = self.clock()
        if not force and self._last_maintain is not None and \
                t - self._last_maintain < self.schedule_interval:
            return
        self._last_maintain = t
        for run_id in reap_stale_runs(self.conn):
            print(f"멈춘 실행 정리: {run_id} → failed (worker lost)", flush=True)
        for o in enqueue_due_schedules(self.conn, self.now()):
            slot = o.slot.strftime("%Y-%m-%d %H:%M")
            if o.action == "enqueued":
                print(f"자동 실행 요청 추가: {o.source} {slot} 슬롯 → {o.run_id}", flush=True)
            else:
                print(f"자동 실행 건너뜀: {o.source} {slot} 슬롯 (이미 대기·실행 중)", flush=True)

    def run_one(self) -> bool:
        """대기열에서 1건을 가져가 실행. 가져간 게 있으면 참."""
        run = claim_next_run(self.conn, self.wid)
        if run is None:
            return False
        who = f" · 요청자 {run.requested_by}" if run.requested_by else ""
        print(f"실행 시작: {run.id} ({run.source}, {run.trigger}{who}) 옵션 {run.options}",
              flush=True)
        log = (RunLogWriter(self.conn, "collection", run.id, secrets=secret_values(self.env))
               if self.logs_enabled else None)
        status = execute_run(self.conn, run, worker_id=self.wid, data_dir=self.data_dir,
                             env=self.env, stop_requested=self.stop, on_tick=self.maintain,
                             store=self.store, log=log)
        print(f"실행 끝: {run.id} → {status}", flush=True)
        return True

    def loop(self, *, poll: float, once: bool) -> None:
        self.maintain(force=True)
        while not self.stop():
            took = self.run_one()
            if once:
                if not took:
                    print("대기열 비어 있음 — 종료", flush=True)
                return
            if took:
                continue
            deadline = self.clock() + poll
            while not self.stop() and self.clock() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - self.clock())))
            self.maintain()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.worker", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--poll", type=float, default=5.0, help="대기열 확인 간격(초), 기본 5")
    p.add_argument("--once", action="store_true", help="대기열 1건만 처리하고 종료")
    p.add_argument("--store", choices=("file", "db"), default="db",
                   help="수집 결과 저장소 (기본 db: 같은 DATABASE_URL의 notices)")
    p.add_argument("--data-dir", type=pathlib.Path, default=DEFAULT_DATA_DIR)
    p.add_argument("--queues", default=",".join(QUEUES),
                   help="처리할 대기열 (쉼표로 구분, 기본 collection,structuring)")
    p.add_argument("--structuring-data-dir", type=pathlib.Path, default=STRUCTURING_DATA_DIR,
                   help="구조화 usage 로그·배치 상태 폴더 (기본 data, 구조화 CLI와 같다)")
    p.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    args = p.parse_args(argv)
    queues = [q.strip() for q in args.queues.split(",") if q.strip()]
    if not queues or any(q not in QUEUES for q in queues):
        p.error(f"--queues는 {', '.join(QUEUES)} 중 쉼표로 구분: {args.queues!r}")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    # .env에서는 필요한 키 한 줄씩만 읽는다 (다른 값은 읽어 두지도 출력하지도 않는다)
    env: dict[str, str] = {}
    for key in (DB_ENV, ATTACHMENTS_ENV, KEY_ENV, ANTHROPIC_KEY_ENV, MOCK_ENV, MAX_COST_ENV,
                STRUCTURED_ENV):
        value = os.environ.get(key)
        if value is None:
            value = read_env_value(args.env_file, key)
        if value is not None:
            env[key] = value
    url = env.get(DB_ENV)
    if not url:
        print(f"{DB_ENV}가 없다 — BE와 같은 개발 DB 주소를 환경변수나 .env에 넣는다 "
              "(.env.example 참고)", file=sys.stderr)
        return 2

    wid = worker_id()
    attachments = env_flag(env.get(ATTACHMENTS_ENV))
    print(f"수집 워커 시작 — {wid}")
    print(f"DB: {describe_db(url)}")
    print(f"첨부파일 수집 스위치({ATTACHMENTS_ENV}): {'켜짐' if attachments else '꺼짐'}"
          + (" — 요청에 attachments=true일 때만 받는다 (ADR-009: 학교 허가 전 운영 금지)"
             if attachments else " — 요청에 attachments=true가 있어도 받지 않는다"))
    print(f"원문 저장: {'DB notices' if args.store == 'db' else args.data_dir} · 대기열 확인 {args.poll:g}초마다 · 자동 실행 시각 확인 "
          f"{SCHEDULE_INTERVAL:.0f}초마다")
    if "structuring" in queues:
        mock = is_mock(env)
        print(f"구조화 대기열: {'LLM_MOCK (가짜 응답)' if mock else '실제 API'} · API 키 "
              f"{'있음' if env.get(ANTHROPIC_KEY_ENV) else '없음'} · 1회 상한 "
              f"${max_cost_usd(env):g} ({MAX_COST_ENV})")
    print("세종대 요청은 이 PC에서 나간다 (요청 간격 10초 이상). Ctrl+C로 종료.", flush=True)

    stop = StopFlag()
    previous = signal.signal(signal.SIGINT, stop.handle)
    try:
        return run_queues(url, args, env, wid, stop, queues)
    except KeyboardInterrupt:
        print("즉시 중단", flush=True)
        return 130
    finally:
        signal.signal(signal.SIGINT, previous)


def run_queues(url: str, args, env: dict[str, str], wid: str, stop: StopFlag,
               queues: list[str]) -> int:
    """대기열마다 자기 DB 연결로 돌린다. 수집은 메인 스레드, 구조화는 별도 스레드 (긴 배치가 수집을 막지 않게)."""
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
    except psycopg.OperationalError as e:
        print(f"DB 접속 실패: {one_line_error(e)}", file=sys.stderr)
        return 2
    with conn:
        run_collection_queue = "collection" in queues
        structuring_ok = False
        if "structuring" in queues:
            structuring_ok = structuring_db.tables_ready(conn)
            if not structuring_ok:
                print("structuring_runs·run_logs 테이블이 없다 — BE 마이그레이션을 먼저 적용한다 "
                      "(ADR-004)" + (" — 구조화 대기열은 건너뛴다" if run_collection_queue else ""),
                      file=sys.stderr)
                if not run_collection_queue:
                    return 2
        worker = None
        if run_collection_queue:
            if not tables_ready(conn):
                print("collection_runs·collection_schedules 테이블이 없다 — BE 마이그레이션을 "
                      "먼저 적용한다 (ADR-004)", file=sys.stderr)
                return 2
            store = None
            if args.store == "db":
                if not tables_ready_notices(conn):
                    print("notices·scholarship_records 테이블이 없다 — BE 마이그레이션을 "
                          "먼저 적용한다 (ADR-004)", file=sys.stderr)
                    return 2
                store = DbNoticeStore(conn)
            logs_ok = run_logs.tables_ready(conn)
            if not logs_ok:
                print("run_logs 테이블이 없다 — 수집 로그는 쓰지 않는다 (BE 마이그레이션 필요)",
                      file=sys.stderr)
            worker = Worker(conn, wid=wid, data_dir=args.data_dir, env=env, stop=stop,
                            store=store, logs_enabled=logs_ok)

        thread = None
        if structuring_ok:
            sconn_url = url
            if worker is None:  # 구조화만: 메인 스레드에서 이 연결로
                StructuringWorker(conn, wid=wid, env=env, stop=stop,
                                  data_dir=args.structuring_data_dir).loop(
                    poll=args.poll, once=args.once)
                return _done()
            thread = threading.Thread(
                target=_structuring_thread, name="structuring", daemon=True,
                args=(sconn_url, wid, env, stop, args))
            thread.start()
        try:
            if worker is not None:
                worker.loop(poll=args.poll, once=args.once)
        finally:
            if thread is not None:
                if not args.once:
                    stop.requested = True  # 수집 루프가 끝났으면 구조화 스레드도 멈춘다
                thread.join()
    return _done()


def _done() -> int:
    print("워커 종료", flush=True)
    return 0


def _structuring_thread(url: str, wid: str, env: dict[str, str], stop: StopFlag, args) -> None:
    """구조화 루프 (자기 DB 연결). 연결 실패·예외는 출력만 하고 수집은 계속 돈다."""
    try:
        with psycopg.connect(url, autocommit=True, connect_timeout=10) as sconn:
            StructuringWorker(sconn, wid=wid, env=env, stop=stop,
                              data_dir=args.structuring_data_dir).loop(
                poll=args.poll, once=args.once)
    except Exception as e:  # noqa: BLE001
        print(f"구조화 스레드 종료: {type(e).__name__}: {one_line_error(e)[:200]}",
              file=sys.stderr, flush=True)


def one_line_error(e: BaseException) -> str:
    return " ".join(str(e).split())


if __name__ == "__main__":
    sys.exit(main())
