"""수집 CLI — `run_collection`을 부르는 얇은 껍데기. 사람이 직접 실행한다.

    uv run python -m sejong_pipeline.collect sejong-board --since 2019-01-01 --max-pages 3
    uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --only-new   # 증분
    uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --dry-run    # 목록만
    uv run python -m sejong_pipeline.collect kosaf-api --dry-run                     # 한국장학재단 API
    uv run python -m sejong_pipeline.collect dreamspon --dry-run                     # 후보 찾기 (기본 꺼짐)
    uv run python -m sejong_pipeline.collect import-files --from data/raw/sejong_board

저장소: `--store db`(기본, `DATABASE_URL`의 `notices`) 또는 `--store file`(`data/raw`). `DATABASE_URL`이
없으면 안내 후 파일 저장으로 진행한다. `import-files`는 파일 저장분을 DB로 옮긴다.

Ctrl+C 한 번: 진행 중 요청이 끝나면 멈추고 지금까지 결과를 저장·출력 (종료 코드 130).
Ctrl+C 두 번: 즉시 중단.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import sys
from datetime import date

import psycopg

from sejong_pipeline.collect import (
    ATTACHMENTS_ENV,
    DEFAULT_DATA_DIR,
    SOURCES,
    CollectOptions,
    ProgressEvent,
    env_flag,
    run_collection,
)
from sejong_pipeline.sources.kosaf_api import KEY_ENV
from sejong_pipeline.store_db import DbNoticeStore, DbNotReady, connect, import_files

DB_ENV = "DATABASE_URL"


def read_env_value(path: pathlib.Path, key: str) -> str | None:
    """`.env`에서 `key` 한 줄만 읽는다. 다른 값(비밀값 포함)은 읽어 두지도 출력하지도 않는다."""
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() == key:
            return value.strip().strip("'\"")
    return None


class CancelOnSigint:
    """첫 SIGINT는 취소 표시, 두 번째는 즉시 KeyboardInterrupt."""

    def __init__(self) -> None:
        self.requested = False

    def __call__(self) -> bool:
        return self.requested

    def handle(self, signum, frame) -> None:
        if self.requested:
            raise KeyboardInterrupt
        self.requested = True
        print("\n취소 요청 — 진행 중 요청이 끝나면 멈춘다 (한 번 더 누르면 즉시 중단)", flush=True)


def _print_event(event: ProgressEvent) -> None:
    if event.kind == "finish":
        return
    prefix = {"warning": "경고: ", "error": "오류: "}.get(event.kind, "")
    print(prefix + event.message, flush=True)


def database_url(env_file: pathlib.Path) -> str | None:
    """`DATABASE_URL` — 환경변수가 먼저, 없으면 `.env`에서 그 한 줄만."""
    return os.environ.get(DB_ENV) or read_env_value(env_file, DB_ENV) or None


def open_db(env_file: pathlib.Path):
    """(연결, 안내 문구). 접속 정보가 없으면 (None, None)."""
    from sejong_pipeline.worker.__main__ import describe_db

    url = database_url(env_file)
    if not url:
        return None, None
    return connect(url), describe_db(url)


def import_main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.collect import-files",
                                description="파일 저장분(FileNoticeStore)을 DB notices로 upsert")
    p.add_argument("--from", dest="source_dir", type=pathlib.Path, required=True,
                   help="예: data/raw/sejong_board (폴더 안 *.json, runs/ 제외)")
    p.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    args = p.parse_args(argv)
    if not args.source_dir.is_dir():
        print(f"폴더가 아니다: {args.source_dir}", file=sys.stderr)
        return 2
    try:
        conn, where = open_db(args.env_file)
    except (psycopg.Error, DbNotReady) as e:
        print(f"DB 사용 불가: {' '.join(str(e).split())}", file=sys.stderr)
        return 2
    if conn is None:
        print(f"{DB_ENV}가 없다 — BE와 같은 개발 DB 주소를 환경변수나 .env에 넣는다 "
              "(.env.example 참고)", file=sys.stderr)
        return 2
    print(f"DB: {where}\n가져올 폴더: {args.source_dir}", flush=True)
    with conn:
        counts = import_files(args.source_dir, DbNoticeStore(conn), progress=lambda m: print(m))
    print(f"\n결과: new {counts['new']} · changed {counts['changed']} · "
          f"unchanged {counts['unchanged']} · skipped {counts['skipped']} · "
          f"failed {counts['failed']}")
    if not any(counts.values()):
        print(f"가져올 파일이 없다: {args.source_dir} (*.json, runs/ 제외) — 폴더를 확인한다",
              file=sys.stderr)
        return 1
    return 1 if counts["failed"] else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "import-files":
        return import_main(argv[1:])
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.collect", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", choices=sorted(SOURCES))
    p.add_argument("--since", type=date.fromisoformat, help="이 날짜(YYYY-MM-DD) 이후 글만")
    p.add_argument("--max-pages", type=int, help="목록 페이지 수 상한 (페이지당 10건)")
    p.add_argument("--attachments", action="store_true",
                   help=f"첨부파일 수집 켜기 ({ATTACHMENTS_ENV}보다 우선). ADR-009 조건 확인")
    p.add_argument("--dry-run", action="store_true", help="목록만 보고 상세·저장은 하지 않음")
    p.add_argument("--only-new", action="store_true", help="이미 저장한 글은 다시 받지 않음")
    p.add_argument("--store", choices=("file", "db"),
                   help="저장소 (기본 db: DATABASE_URL의 notices. DATABASE_URL이 없으면 file로 안내)")
    p.add_argument("--data-dir", type=pathlib.Path, default=DEFAULT_DATA_DIR)
    p.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if args.attachments:
        attachments = True
    elif ATTACHMENTS_ENV in os.environ:
        attachments = env_flag(os.environ[ATTACHMENTS_ENV])
    else:
        attachments = env_flag(read_env_value(args.env_file, ATTACHMENTS_ENV))

    # 인증키는 .env에서 그 한 줄만 읽어 옵션으로 넘긴다 (os.environ에 넣지 않고 출력도 안 한다)
    service_key = os.environ.get(KEY_ENV) or read_env_value(args.env_file, KEY_ENV) or None

    spec = SOURCES[args.source]
    source_enabled = None
    if spec.enabled_env is not None:
        source_enabled = env_flag(os.environ.get(spec.enabled_env)
                                  or read_env_value(args.env_file, spec.enabled_env))
    if spec.file_only and args.store == "db":
        p.error(f"{args.source}은 파일로만 저장한다 (--store file)")

    store = None
    conn = None
    if not args.dry_run and args.store != "file" and not spec.file_only:
        try:
            conn, where = open_db(args.env_file)
        except (psycopg.Error, DbNotReady) as e:
            print(f"DB 사용 불가: {' '.join(str(e).split())}", file=sys.stderr)
            return 2
        if conn is None and args.store == "db":
            print(f"{DB_ENV}가 없다 — 환경변수나 .env에 넣는다 (.env.example 참고)", file=sys.stderr)
            return 2
        if conn is None:
            print(f"안내: {DB_ENV}가 없어 파일 저장(--store file, {args.data_dir})으로 진행한다. "
                  "DB에 저장하려면 .env.example을 보고 DATABASE_URL을 넣는다.", flush=True)
        else:
            store = DbNoticeStore(conn)
            print(f"저장소: DB {where} (notices)", flush=True)

    cancel = CancelOnSigint()
    previous = signal.signal(signal.SIGINT, cancel.handle)
    try:
        result = run_collection(args.source, CollectOptions(
            since=args.since, max_pages=args.max_pages, dry_run=args.dry_run,
            only_new=args.only_new, attachments_enabled=attachments, should_cancel=cancel,
            data_dir=args.data_dir, store=store, service_key=service_key,
            source_enabled=source_enabled,
        ), progress=_print_event)
    finally:
        signal.signal(signal.SIGINT, previous)
        if conn is not None:
            conn.close()

    c = result.counts
    elapsed = (result.finished_at - result.started_at).total_seconds()
    print(f"\n결과: new {c['new']} · changed {c['changed']} · unchanged {c['unchanged']} · "
          f"skipped {c['skipped']} · failed {c['failed']} (목록 {result.listed}건, "
          f"{elapsed:.0f}초{', 취소됨' if result.cancelled else ''})")
    for err in result.errors:
        print(f"  실패 {err['source_id'] or '-'}: {err['error']}")
    if result.cancelled:
        return 130
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
