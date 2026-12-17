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
from sejong_pipeline.worker.db import claim_next_run, reap_stale_runs, tables_ready
from sejong_pipeline.worker.run import execute_run
from sejong_pipeline.worker.schedule import enqueue_due_schedules

DB_ENV = "DATABASE_URL"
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
                 store: NoticeStore | None = None):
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
        status = execute_run(self.conn, run, worker_id=self.wid, data_dir=self.data_dir,
                             env=self.env, stop_requested=self.stop, on_tick=self.maintain,
                             store=self.store)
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
    p.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    # .env에서는 필요한 키 한 줄씩만 읽는다 (다른 값은 읽어 두지도 출력하지도 않는다)
    env: dict[str, str] = {}
    for key in (DB_ENV, ATTACHMENTS_ENV, KEY_ENV):
        value = os.environ.get(key)
        if value is None:
            value = read_env_value(args.env_file, key)
        if value is not None:
            env[key] = value
    if env.get(KEY_ENV):
        os.environ.setdefault(KEY_ENV, env[KEY_ENV])  # kosaf_api 출처가 환경변수에서 읽는다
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
    print("세종대 요청은 이 PC에서 나간다 (요청 간격 10초 이상). Ctrl+C로 종료.", flush=True)

    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
    except psycopg.OperationalError as e:
        print(f"DB 접속 실패: {one_line_error(e)}", file=sys.stderr)
        return 2
    stop = StopFlag()
    previous = signal.signal(signal.SIGINT, stop.handle)
    try:
        with conn:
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
            Worker(conn, wid=wid, data_dir=args.data_dir, env=env, stop=stop, store=store).loop(
                poll=args.poll, once=args.once)
    except KeyboardInterrupt:
        print("즉시 중단", flush=True)
        return 130
    finally:
        signal.signal(signal.SIGINT, previous)
    print("워커 종료", flush=True)
    return 0


def one_line_error(e: BaseException) -> str:
    return " ".join(str(e).split())


if __name__ == "__main__":
    sys.exit(main())
