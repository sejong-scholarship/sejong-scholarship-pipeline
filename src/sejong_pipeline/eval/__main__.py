"""평가 CLI.

    uv run python -m sejong_pipeline.eval score --labels eval/goldset --pred eval/runs/<시각>
    uv run python -m sejong_pipeline.eval agree --a eval/goldset-pilot/이름A --b eval/goldset-pilot/이름B
    uv run python -m sejong_pipeline.eval run --goldset eval/goldset --out eval/runs/<시각> --dry-run

`score`는 API를 부르지 않는다. `run`은 `structure`와 같은 안전장치(`--dry-run` · `--yes` · `--max-cost-usd`
· `--limit`)를 쓰고, `LLM_MOCK=true`면 가짜 응답이다. 실제 실행은 사람이 한다.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from datetime import datetime

from sejong_pipeline.eval import run as eval_run
from sejong_pipeline.eval import score as eval_score
from sejong_pipeline.structuring import MODEL, runner, usage_log
from sejong_pipeline.structuring.cost import estimate_run, split_oversized
from sejong_pipeline.structuring.factory import MissingApiKey, is_mock, make_client

DEFAULT_MAX_COST = 2.0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.eval")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("score", help="라벨과 예측을 비교해 정확도 출력 (API 호출 없음)")
    s.add_argument("--labels", type=pathlib.Path, required=True, help="라벨 폴더 (예: eval/goldset)")
    s.add_argument("--pred", type=pathlib.Path, required=True, help="예측 폴더 (eval run의 --out)")
    s.add_argument("--max-cases", type=int, default=10, help="필드별 틀린 사례 출력 수")
    s.add_argument("--strict", action="store_true",
                   help="미완료 라벨이나 읽지 못한 JSON이 하나라도 있으면 종료 코드 1 (최종 보고용)")
    s.add_argument("--json", type=pathlib.Path,
                   help="채점 결과를 JSON으로도 저장 (필드별 점수·공고별 정오답·실행 통계, 그래프·표용)")
    g = sub.add_parser("agree", help="라벨 대 라벨 비교: 시범 10건 두 사람 라벨의 5필드 불일치 (API 없음)")
    g.add_argument("--a", type=pathlib.Path, required=True, help="라벨러 A 폴더")
    g.add_argument("--b", type=pathlib.Path, required=True, help="라벨러 B 폴더")
    a = sub.add_parser("reapply", help="저장된 예측에 후처리 정규화를 다시 적용해 새 폴더에 저장 (API 호출 없음)")
    a.add_argument("--pred", type=pathlib.Path, required=True)
    a.add_argument("--out", type=pathlib.Path, required=True)
    a.add_argument("--goldset", type=pathlib.Path, default=pathlib.Path("eval/goldset"),
                   help="원문(.txt) 폴더 — 밀려난 조건을 새 값 검사 규칙으로 복원할 때 쓴다")
    r = sub.add_parser("run", help="정답셋 원문을 구조화해 예측 저장")
    r.add_argument("--goldset", type=pathlib.Path, default=pathlib.Path("eval/goldset"))
    r.add_argument("--out", type=pathlib.Path, help="기본: eval/runs/<현재 시각>")
    r.add_argument("--limit", type=int, help="앞에서부터 N건만 (기본: 전부)")
    r.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST)
    r.add_argument("--yes", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--data-dir", type=pathlib.Path, default=pathlib.Path("data"))
    r.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path(".env"))
    return p


def cmd_score(args) -> int:
    if not args.labels.is_dir() or not args.pred.is_dir():
        print("--labels와 --pred는 폴더여야 한다", file=sys.stderr)
        return 2
    report = eval_score.score(args.labels, args.pred)
    if report.labels == 0:
        print(f"채점할 라벨이 없다: {args.labels} (미완료 {len(report.incomplete)}건·제외 "
              f"{len(report.excluded)}건 제외) — 라벨은 사람이 `<source_id>.json`으로 단다 "
              "(eval/goldset/README.md)", file=sys.stderr)
        return 2
    print(eval_score.format_report(report, max_cases=args.max_cases))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(eval_score.to_json(report), ensure_ascii=False, indent=1) + "\n",
                             encoding="utf-8")
    if args.strict and (report.incomplete or report.load_errors):
        print(f"--strict: 미완료 {len(report.incomplete)}건 · 읽지 못한 JSON {len(report.load_errors)}건 "
              "— 최종 보고로 쓸 수 없다", file=sys.stderr)
        return 1
    if report.load_errors:
        print(f"읽지 못한 JSON {len(report.load_errors)}건 — 채점에서 빠졌다 (종료 코드 2)", file=sys.stderr)
        return 2
    return 0


def cmd_agree(args) -> int:
    if not args.a.is_dir() or not args.b.is_dir():
        print("--a와 --b는 폴더여야 한다", file=sys.stderr)
        return 2
    report = eval_score.agree(args.a, args.b)
    print(eval_score.format_agree(report))
    if report.load_errors:
        print(f"읽지 못한 JSON {len(report.load_errors)}건 — 비교에서 빠졌다 (종료 코드 2)", file=sys.stderr)
        return 2
    return 0


def cmd_reapply(args) -> int:
    """저장된 레코드에 레코드 단위 정규화를 다시 적용한다 (모델 출력 원본이 아니므로 flat 단계 규칙은 불가):
    전 계열 학과 조건 제거, 필수 배열 보충, 값 검사로 밀려난 조건·일정("원문 근거 검증 실패" unparsed)과
    스키마 검증으로 밀려난 그룹 하나짜리 any_of의 재판단·복원."""
    import json

    from sejong_pipeline.schema.validate import normalize_ws, validate
    from sejong_pipeline.structuring.postprocess import (
        _fix_by_schema,
        drop_all_field_departments,
        restore_failed_conditions,
        restore_failed_schedule,
    )
    if not args.pred.is_dir():
        print("--pred는 폴더여야 한다", file=sys.stderr)
        return 2
    texts = {t.stem: normalize_ws(t.read_text(encoding="utf-8"))
             for folder in eval_run.SOURCE_DIRS for t in (args.goldset / folder).glob("*.txt")}
    args.out.mkdir(parents=True, exist_ok=True)
    changed = restored = 0
    for f in sorted(args.pred.glob("*.json")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        if not f.name.startswith("_") and isinstance(doc, dict):  # _run.json·_score.json 등은 그대로 복사
            n = len(drop_all_field_departments(doc))
            for key in ("self_checks", "documents"):
                if key not in doc:
                    doc[key] = []
                    n += 1
            back = restore_failed_conditions(doc, texts[f.stem]) if f.stem in texts else []
            if back:  # 복원한 조건이 스키마에 안 맞으면 다시 unparsed로
                doc, _ = _fix_by_schema(doc, [])
            if f.stem in texts:
                back += restore_failed_schedule(doc, texts[f.stem])
            restored += len(back)
            if n or back:
                changed += 1
                errs = validate("eligibility", doc)
                if errs:
                    print(f"{f.name}: 정규화 뒤 스키마 오류 {errs[:1]}", file=sys.stderr)
        (args.out / f.name).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"재적용: {changed}건 변경 (조건·일정 복원 {restored}개) → {args.out}")
    return 0


def cmd_run(args) -> int:
    notices = eval_run.load_goldset(args.goldset)
    if args.limit:
        notices = notices[: args.limit]
    if not notices:
        print(f"원문(.txt)이 없다: {args.goldset}", file=sys.stderr)
        return 2
    mock = is_mock(args.env_file)
    notices, excluded = split_oversized(notices)
    for e in excluded:
        print(f"제외: {e.notice.source_id} — 입력 추정 {e.tokens:,} 토큰 (100K 초과, 고가 단가 구간)")
    est = estimate_run(notices, batch=False)
    cost = 0.0 if mock else est.worst_cost_usd
    print(f"모델 {MODEL} · {'LLM_MOCK (가짜 응답, 비용 0)' if mock else '실제 API'}")
    print("--- 실행 전 추정 (로컬 계산, API 호출 없음) ---")
    for line in est.lines():
        print("  " + line)
    print(f"  1회 상한 ${args.max_cost_usd:g} (최악 비용 기준)")
    if args.dry_run:
        print("--dry-run: 여기까지.")
        return 0
    if cost > args.max_cost_usd:
        print(f"최악 비용 ${cost:.4f}가 상한 ${args.max_cost_usd:g}를 넘는다 — 거부", file=sys.stderr)
        return 3
    if not args.yes:
        print("실행하려면 --yes를 붙인다 (지금은 아무것도 호출하지 않았다).")
        return 1
    try:
        client, _ = make_client(args.env_file, args.data_dir / "llm-batches")
    except MissingApiKey as e:
        print(str(e), file=sys.stderr)
        return 2
    out = args.out or pathlib.Path("eval/runs") / datetime.now().strftime("%Y%m%d-%H%M%S")
    sink = eval_run.FileSink(out)
    usage_path = args.data_dir / "llm-usage.jsonl"
    try:
        summary = runner.run_sync(notices, client, sink, mock=mock, usage_path=usage_path,
                                  progress=print)
    except KeyboardInterrupt:
        print("중단 — 지금까지 저장한 예측은 유지된다.")
        return 130
    sink.write_run_file(model=client.model, mock=mock, summary=summary)
    u = summary.usage
    print(f"예측 저장: {out} · " + " · ".join(f"{k} {n}" for k, n in sorted(summary.counts.items())))
    print(f"usage: 입력 {u.input:,} · 출력 {u.output:,} · 캐시 읽기 {u.cache_read:,} · "
          f"비용 ${summary.cost_usd:.4f}")
    t = usage_log.totals(usage_path)
    print(f"누적(실제 호출분): {t['calls']}건 · ${t['cost_usd']:.4f}")
    print(f"채점: uv run python -m sejong_pipeline.eval score --labels {args.goldset} --pred {out}")
    return 1 if summary.aborted else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return {"score": cmd_score, "agree": cmd_agree, "run": cmd_run, "reapply": cmd_reapply}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
