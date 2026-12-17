"""공고 자격요건 구조화 CLI (사람이 실행한다).

    uv run python -m sejong_pipeline.structure --dry-run                    # 대상·예상 비용만
    uv run python -m sejong_pipeline.structure --limit 10 --yes             # 소량 실행
    uv run python -m sejong_pipeline.structure --source kosaf_api --batch --yes
    uv run python -m sejong_pipeline.structure --resume <batch_id>          # Ctrl+C 뒤 결과 수거

`LLM_MOCK=true`면 가짜 응답(비용 0, API 키 불필요). 에이전트·테스트·CI는 항상 이 모드다. 이 모드에서 DB에
쓰려면 `--allow-mock-db`가 필요하고, 그때도 `model = 'mock'`·상태 `structured`(게시 안 함)로만 저장한다.

종료 코드: 0 정상 · 1 `--yes` 없음/중단 · 2 설정 오류 · 3 비용 상한 초과 · 4 미수거 배치와 공고 중복 ·
5 mock 결과의 DB 쓰기 거부 · 130 Ctrl+C.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

from sejong_pipeline.collect.__main__ import open_db
from sejong_pipeline.store_db import DbNotReady
from sejong_pipeline.structuring import MODEL, db, runner, usage_log
from sejong_pipeline.structuring.cost import HIGH_TIER_PROMPT_TOKENS, estimate_run, split_oversized
from sejong_pipeline.structuring.factory import MissingApiKey, is_mock, make_client
from sejong_pipeline.structuring.runner import BatchInterrupted, Summary

DEFAULT_LIMIT = 10
DEFAULT_MAX_COST = 2.0
EXIT_DUPLICATE_BATCH = 4
EXIT_MOCK_DB_REFUSED = 5
MOCK_MODEL = "mock"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.structure",
                                description="notices(collected)를 LLM으로 구조화해 scholarship_records에 저장")
    p.add_argument("--source", choices=db.SOURCES, help="출처 (기본: 전부)")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"최대 건수 (기본 {DEFAULT_LIMIT})")
    p.add_argument("--batch", action="store_true", help="Message Batches로 제출 (50%% 할인, 최대 24시간)")
    p.add_argument("--resume", metavar="BATCH_ID", help="이전에 제출한 배치의 결과만 수거")
    p.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST,
                   help=f"1회 실행 비용 상한 (최악 비용 기준, 기본 ${DEFAULT_MAX_COST:g})")
    p.add_argument("--allow-mock-db", action="store_true",
                   help="LLM_MOCK 결과를 DB에 쓴다 (model='mock', 상태 structured, 게시 안 함)")
    p.add_argument("--yes", action="store_true", help="확인 없이 실행 (없으면 추정치만 보고 종료)")
    p.add_argument("--dry-run", action="store_true", help="대상과 예상 비용만 출력 (API 호출 없음)")
    p.add_argument("--retry-failed", action="store_true", help="failed 공고도 다시 대상에 포함")
    p.add_argument("--poll-seconds", type=float, default=runner.POLL_SECONDS, help="배치 상태 확인 간격")
    p.add_argument("--data-dir", type=pathlib.Path, default=pathlib.Path("data"))
    p.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    return p


def _print_summary(summary: Summary, usage_path: pathlib.Path, mock: bool) -> None:
    u = summary.usage
    print("--- 결과 ---")
    for key, n in sorted(summary.counts.items()):
        print(f"  {key}: {n}")
    print(f"  근거 검증 실패 {summary.quotes_failed}/{summary.quotes_total} · "
          f"unparsed로 옮긴 항목 {summary.moved_to_unparsed}")
    print(f"이번 실행 usage: 입력 {u.input:,} · 출력 {u.output:,} · 캐시 읽기 {u.cache_read:,} · "
          f"캐시 쓰기 {u.cache_write:,} · 비용 ${summary.cost_usd:.4f}"
          + (" (mock — 비용 0)" if mock else ""))
    t = usage_log.totals(usage_path)
    print(f"누적(실제 호출분, {usage_path}): {t['calls']}건 · 입력 {t['input']:,} · 출력 {t['output']:,} · "
          f"${t['cost_usd']:.4f}")
    for err in summary.errors[:5]:
        print(f"  오류: {err}")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    usage_path = args.data_dir / "llm-usage.jsonl"
    state_dir = args.data_dir / "llm-batches"

    try:
        conn, where = open_db(args.env_file)
    except DbNotReady as e:
        print(str(e), file=sys.stderr)
        return 2
    if conn is None:
        print("DATABASE_URL이 없다 — 환경변수나 .env에 넣는다 (.env.example 참고)", file=sys.stderr)
        return 2
    try:
        return _run(args, conn, where, usage_path, state_dir)
    finally:
        conn.close()


def _client(args, state_dir):
    try:
        return make_client(args.env_file, state_dir)[0]
    except MissingApiKey as e:
        print(str(e), file=sys.stderr)
        return None


def _mock_db_refused(args, mock: bool) -> bool:
    if mock and not args.allow_mock_db:
        print("LLM_MOCK 결과는 DB에 쓰지 않는다 — 쓰려면 --allow-mock-db (model='mock', 상태 "
              "structured, 게시 안 함). 대상·비용만 보려면 --dry-run.", file=sys.stderr)
        return True
    return False


def _run(args, conn, where, usage_path, state_dir) -> int:
    mock = is_mock(args.env_file)
    print(f"DB: {where} · 모델 {MODEL} · {'LLM_MOCK (가짜 응답, 비용 0)' if mock else '실제 API'}")

    def handle(notice, outcome):
        # mock 결과는 실제 모델 이름·게시 상태로 DB에 들어가면 안 된다
        return db.apply_outcome(conn, notice, outcome, MOCK_MODEL if mock else MODEL,
                                publish=not mock)


    if args.resume:
        if _mock_db_refused(args, mock):
            return EXIT_MOCK_DB_REFUSED
        client = _client(args, state_dir)
        if client is None:
            return 2
        try:
            state = runner.load_batch_state(state_dir, args.resume)
        except FileNotFoundError as e:
            print(str(e), file=sys.stderr)
            return 2
        notices = db.select_notices(conn, limit=len(state["notice_ids"]) or 1,
                                    retry_failed=True, ids=state["notice_ids"])
        print(f"배치 {args.resume} 결과 수거 — 아직 처리되지 않은 공고 {len(notices)}건")
        if not notices:
            runner.mark_batch_collected(state_dir, args.resume)
            return 0
        try:
            runner.wait_for_batch(client, args.resume, poll_seconds=args.poll_seconds, progress=print)
        except BatchInterrupted:
            print(f"중단. 다시: --resume {args.resume}")
            return 130
        summary = runner.collect_batch(client, args.resume, notices, handle, mock=mock,
                                       usage_path=usage_path,
                                       submitted_hashes=state.get("content_hashes") or {})
        runner.mark_batch_collected(state_dir, args.resume)
        _print_summary(summary, usage_path, mock)
        return 0

    notices = db.select_notices(conn, source=args.source, limit=args.limit,
                                retry_failed=args.retry_failed)
    notices, excluded = split_oversized(notices)
    est = estimate_run(notices, batch=args.batch)
    cost = 0.0 if mock else est.worst_cost_usd  # 상한은 최악 비용과 비교한다
    print("--- 실행 전 추정 (로컬 계산, API 호출 없음) ---")
    for line in est.lines():
        print("  " + line)
    if mock:
        print("  LLM_MOCK: 실제 비용 0")
    print(f"  1회 상한 ${args.max_cost_usd:g} (최악 비용 기준)")
    if excluded:
        print(f"  제외 {len(excluded)}건 — 입력 추정이 {HIGH_TIER_PROMPT_TOKENS:,} 토큰을 넘어 고가 단가 "
              "구간이다 (직접 줄이거나 따로 처리):")
        for e in excluded:
            print(f"    - {e.notice.id} ({e.notice.source}/{e.notice.source_id}) "
                  f"{e.tokens:,} 토큰 · {e.notice.title[:40]}")
    if not notices:
        print("대상 공고가 없다 (status = collected인 신청 공고).")
        return 0
    if args.dry_run:
        print("--dry-run: 여기까지.")
        return 0
    if cost > args.max_cost_usd:
        print(f"최악 비용 ${cost:.4f}가 상한 ${args.max_cost_usd:g}를 넘는다 — 거부. "
              "--limit을 줄이거나 --max-cost-usd를 올린다.", file=sys.stderr)
        return 3
    if not args.yes:
        print("실행하려면 --yes를 붙인다 (지금은 아무것도 호출하지 않았다).")
        return 1

    if _mock_db_refused(args, mock):
        return EXIT_MOCK_DB_REFUSED
    pending = runner.pending_batches(state_dir, [n.id for n in notices], mock=mock)
    if pending:
        for bid, ids in pending.items():
            print(f"이미 제출했고 아직 수거하지 않은 배치 {bid}에 같은 공고 {len(ids)}건이 있다 "
                  f"— 중복 제출(이중 과금) 거부. 먼저: --resume {bid}", file=sys.stderr)
        return EXIT_DUPLICATE_BATCH

    client = _client(args, state_dir)  # 확인을 모두 통과한 뒤에만 만든다 (API 키도 이때 읽는다)
    if client is None:
        return 2
    if args.batch:
        batch_id = client.submit_batch(notices)
        runner.save_batch_state(state_dir, batch_id, notices, mock)
        print(f"배치 제출: {batch_id} (상태 파일 {state_dir / (batch_id + '.json')}) — "
              f"{args.poll_seconds:g}초마다 확인, Ctrl+C로 끊어도 --resume {batch_id}로 이어간다")
        try:
            runner.wait_for_batch(client, batch_id, poll_seconds=args.poll_seconds, progress=print)
        except BatchInterrupted:
            print(f"중단. 나중에: uv run python -m sejong_pipeline.structure --resume {batch_id}")
            return 130
        summary = runner.collect_batch(client, batch_id, notices, handle, mock=mock,
                                       usage_path=usage_path)
        runner.mark_batch_collected(state_dir, batch_id)
    else:
        try:
            summary = runner.run_sync(notices, client, handle, mock=mock, usage_path=usage_path,
                                      progress=print)
        except KeyboardInterrupt:
            print("중단 — 지금까지 저장한 결과는 유지된다.")
            return 130
    _print_summary(summary, usage_path, mock)
    return 1 if summary.aborted else 0


if __name__ == "__main__":
    sys.exit(main())
