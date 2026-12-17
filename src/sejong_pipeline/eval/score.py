"""정답셋 채점 (스키마 §9). API 호출 없음.

핵심 필드 5개, 공고 단위로 정답이면 1점:
- 학년: `grade_level`·`completed_semesters` 조건 집합이 같음 (둘 다 없음도 정답)
- 학과: `department`의 `include`·`fields` 집합이 같음
- 성적: `gpa`·`percentile_score`·`credits` 조건 집합이 같음 (`term` `min` `scope` `overrides`, AnyOf 구조 포함)
- 소득분위: `income`의 `basis`·`max`가 같음 (둘 다 없음도 정답)
- 신청기간: `is_deadline` 단계의 `end` 날짜와 첫 단계 `start` 날짜가 같음
라벨과 예측은 `source.source_id`(없으면 파일 이름)로 짝짓는다. 비교에서 `evidence`는 본다고 하지 않는다.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from dataclasses import dataclass, field

from sejong_pipeline.schema.validate import collect_quotes, normalize_ws

FIELDS = ("학년", "학과", "성적", "소득분위", "신청기간")
GRADE_TYPES = {"grade_level", "completed_semesters"}
SCORE_TYPES = {"gpa", "percentile_score", "credits"}


def _canon(value):
    """비교용 정규형: evidence 제거, 스칼라 목록은 정렬, 숫자는 float로 통일."""
    if isinstance(value, dict):
        return tuple(sorted((k, _canon(v)) for k, v in value.items() if k != "evidence"))
    if isinstance(value, list):
        items = [_canon(v) for v in value]
        return tuple(sorted(items, key=repr))
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return float(value)
    return value


def _flat(cond: dict):
    return [c for g in cond["any_of"] for c in g] if "any_of" in cond else [cond]


def _select(record: dict, types: set[str], keep: Callable[[dict], dict] | None = None) -> frozenset:
    """조건 중 `types`에 해당하는 것의 정규형 집합. AnyOf는 그룹 구조째로 비교한다."""
    out = set()
    for cond in record.get("conditions") or []:
        inner = _flat(cond)
        if not any(c.get("type") in types for c in inner):
            continue
        shape = (lambda c: keep(c) if keep else c)
        if "any_of" in cond:
            out.add(("any_of", _canon([[shape(c) for c in g] for g in cond["any_of"]])))
        else:
            out.add(_canon(shape(cond)))
    return frozenset(out)


def _day(value) -> str | None:
    return value[:10] if isinstance(value, str) and value else None


def extract(record: dict, field_name: str):
    if field_name == "학년":
        return _select(record, GRADE_TYPES)
    if field_name == "학과":
        return _select(record, {"department"},
                       lambda c: {k: v for k, v in c.items() if k in ("type", "include", "fields")})
    if field_name == "성적":
        return _select(record, SCORE_TYPES)
    if field_name == "소득분위":
        return _select(record, {"income"},
                       lambda c: {k: v for k, v in c.items() if k in ("type", "basis", "max")})
    schedule = record.get("schedule") or []
    deadline = next((s for s in schedule if s.get("is_deadline")), None)
    return (_day(deadline.get("end")) if deadline else None,
            _day(schedule[0].get("start")) if schedule else None)


@dataclass
class Case:
    source_id: str
    label: object
    pred: object


@dataclass
class Report:
    labels: int = 0
    scored: int = 0
    missing_pred: list[str] = field(default_factory=list)
    extra_pred: list[str] = field(default_factory=list)
    correct: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    wrong: dict[str, list[Case]] = field(default_factory=lambda: {f: [] for f in FIELDS})
    quotes_total: int = 0
    quotes_failed: int = 0
    quote_source: str = ""
    unparsed_notices: int = 0
    unparsed_items: int = 0
    structured_items: int = 0

    def accuracy(self, name: str) -> float:
        return self.correct[name] / self.labels if self.labels else 0.0

    @property
    def mean(self) -> float:
        return sum(self.accuracy(f) for f in FIELDS) / len(FIELDS)


def _load_json_files(root: pathlib.Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for path in sorted(root.rglob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        sid = (doc.get("source") or {}).get("source_id") or path.stem
        out[str(sid)] = {"doc": doc, "path": path}
    return out


def _raw_quote_stats(preds: dict[str, dict], labels: dict[str, dict]) -> tuple[int, int]:
    """실행 통계가 없을 때: 예측의 quote를 정답셋 원문(.txt)과 직접 대조한다."""
    total = failed = 0
    for sid, p in preds.items():
        label = labels.get(sid)
        txt = label["path"].with_suffix(".txt") if label else None
        if not txt or not txt.exists():
            continue
        source = normalize_ws(txt.read_text(encoding="utf-8"))
        for _, q in collect_quotes(p["doc"]):
            total += 1
            failed += normalize_ws(q) not in source
    return total, failed


def score(labels_dir: pathlib.Path, pred_dir: pathlib.Path) -> Report:
    labels = _load_json_files(labels_dir)
    preds = _load_json_files(pred_dir)
    report = Report(labels=len(labels))
    report.missing_pred = sorted(set(labels) - set(preds))
    report.extra_pred = sorted(set(preds) - set(labels))
    for sid, lab in labels.items():
        pred = preds.get(sid)
        if pred is None:
            for f in FIELDS:  # 예측이 없으면 틀린 것으로 센다
                report.wrong[f].append(Case(sid, extract(lab["doc"], f), "(예측 없음)"))
            continue
        report.scored += 1
        for f in FIELDS:
            want, got = extract(lab["doc"], f), extract(pred["doc"], f)
            if want == got:
                report.correct[f] += 1
            else:
                report.wrong[f].append(Case(sid, want, got))
        d = pred["doc"]
        un = len(d.get("unparsed") or [])
        report.unparsed_notices += 1 if un else 0
        report.unparsed_items += un
        report.structured_items += len(d.get("conditions") or []) + un

    stats_file = pred_dir / "_run.json"
    if stats_file.exists():
        stats = json.loads(stats_file.read_text(encoding="utf-8"))
        report.quotes_total = stats.get("quotes_total", 0)
        report.quotes_failed = stats.get("quotes_failed", 0)
        report.quote_source = "실행 기록(_run.json): 후처리가 unparsed로 옮기기 전 기준"
    else:
        report.quotes_total, report.quotes_failed = _raw_quote_stats(preds, labels)
        report.quote_source = "예측 JSON을 원문 .txt와 직접 대조"
    return report


def _fmt(v) -> str:
    def plain(x):
        if isinstance(x, tuple) and all(isinstance(i, tuple) and len(i) == 2 and isinstance(
                i[0], str) for i in x) and x:
            return {k: plain(v) for k, v in x}
        if isinstance(x, tuple | frozenset | list):
            return [plain(i) for i in sorted(x, key=repr)] if isinstance(x, frozenset) \
                else [plain(i) for i in x]
        return x
    return json.dumps(plain(v), ensure_ascii=False)


def format_report(r: Report, *, max_cases: int = 10) -> str:
    head = (f"라벨 {r.labels}건 · 예측 매칭 {r.scored}건 · 예측 없음 {len(r.missing_pred)}건 · "
            f"라벨 없는 예측 {len(r.extra_pred)}건")
    lines = [head, "", "필드별 정확도 (공고 단위)"]
    for f in FIELDS:
        lines.append(f"  {f}: {r.accuracy(f):6.1%}  ({r.correct[f]}/{r.labels})")
    lines.append(f"  평균: {r.mean:6.1%}  (목표 85%, 추가 목표 90%)")
    qr = r.quotes_failed / r.quotes_total if r.quotes_total else 0.0
    lines += ["",
              f"근거 quote 검증 실패율: {qr:.1%} ({r.quotes_failed}/{r.quotes_total}) — {r.quote_source}",
              f"unparsed 있는 공고 비율: {r.unparsed_notices / r.scored:.1%} ({r.unparsed_notices}/{r.scored})"
              if r.scored else "unparsed 있는 공고 비율: -",
              f"unparsed 항목 비율: {r.unparsed_items / r.structured_items:.1%} "
              f"({r.unparsed_items}/{r.structured_items}, 조건+unparsed 대비)"
              if r.structured_items else "unparsed 항목 비율: -"]
    if r.missing_pred:
        lines.append(f"예측 없는 라벨: {', '.join(r.missing_pred[:20])}")
    for f in FIELDS:
        if r.wrong[f]:
            lines += ["", f"[{f}] 틀린 사례 {len(r.wrong[f])}건"]
            for c in r.wrong[f][:max_cases]:
                lines.append(f"  - {c.source_id}\n      정답: {_fmt(c.label)}\n      예측: {_fmt(c.pred)}")
            if len(r.wrong[f]) > max_cases:
                lines.append(f"  … 외 {len(r.wrong[f]) - max_cases}건")
    return "\n".join(lines)
