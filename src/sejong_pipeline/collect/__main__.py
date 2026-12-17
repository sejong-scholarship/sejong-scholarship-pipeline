"""수집 CLI — `run_collection`을 부르는 얇은 껍데기. 사람이 직접 실행한다.

    uv run python -m sejong_pipeline.collect sejong-board --since 2019-01-01 --max-pages 3
    uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --only-new   # 증분
    uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --dry-run    # 목록만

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

from sejong_pipeline.collect import (
    ATTACHMENTS_ENV,
    DEFAULT_DATA_DIR,
    SOURCES,
    CollectOptions,
    ProgressEvent,
    env_flag,
    run_collection,
)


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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.collect", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", choices=sorted(SOURCES))
    p.add_argument("--since", type=date.fromisoformat, help="이 날짜(YYYY-MM-DD) 이후 글만")
    p.add_argument("--max-pages", type=int, help="목록 페이지 수 상한 (페이지당 10건)")
    p.add_argument("--attachments", action="store_true",
                   help=f"첨부파일 수집 켜기 ({ATTACHMENTS_ENV}보다 우선). ADR-009 조건 확인")
    p.add_argument("--dry-run", action="store_true", help="목록만 보고 상세·저장은 하지 않음")
    p.add_argument("--only-new", action="store_true", help="이미 저장한 글은 다시 받지 않음")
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

    cancel = CancelOnSigint()
    previous = signal.signal(signal.SIGINT, cancel.handle)
    try:
        result = run_collection(args.source, CollectOptions(
            since=args.since, max_pages=args.max_pages, dry_run=args.dry_run,
            only_new=args.only_new, attachments_enabled=attachments, should_cancel=cancel,
            data_dir=args.data_dir,
        ), progress=_print_event)
    finally:
        signal.signal(signal.SIGINT, previous)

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
