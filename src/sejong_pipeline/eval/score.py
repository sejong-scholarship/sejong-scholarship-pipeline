"""정답셋 채점 (스키마 §9). API 호출 없음.

핵심 필드 5개, 공고 단위로 정답이면 1점:
- 학년: `grade_level`·`completed_semesters` 조건 집합이 같음 (둘 다 없음도 정답)
- 학과: `department`의 `include`·`fields` 집합이 같음
- 성적: `gpa`·`percentile_score`·`credits` 조건 집합이 같음 (`term` `min` `scope` `overrides`)
- 필드마다 그 필드의 타입 조건만 비교한다. AnyOf 안에서도 해당 타입만 뽑아 그룹 구조째 비교 (다른 필드 조건이
  OR에 섞여 있어도 이 필드 채점에 영향 없음, 스키마 §9)
- 소득분위: `income`의 `basis`·`max`가 같음 (둘 다 없음도 정답)
- 신청기간: `is_deadline` 단계의 `end` 날짜와 첫 단계 `start` 날짜가 같음
라벨은 전체 스키마 레코드와 라벨링 도구 형식(`goldset-label`, `none`에 든 필드 = "조건 없음"이 정답) 둘 다 읽는다.
라벨링 도구 라벨이 미완료(미확정 필드 있음)이거나 `notice_type`이 application이 아닌 라벨은 채점에서 빼고 개수만 보고한다.
예측의 `notice_type`이 application이 아니면 그 공고는 5필드 모두 오답이다. 날짜는 KST 기준(`Z`·시각대 포함 변환).
`term`이 `specific`이 아니면 `year`·`semester`, `grade_level.basis`는 비교하지 않는다 (스키마 §5-1).
읽지 못한 JSON은 건너뛰되 오류로 보고한다 (`Report.load_errors`).
라벨과 예측은 `(source.type, source.source_id)`(없으면 폴더 이름·파일 이름)로 짝짓는다. 비교에서 `evidence`는 본다고 하지 않는다.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sejong_pipeline.schema import goldset_label
from sejong_pipeline.schema.validate import collect_quotes, normalize_ws

KST = ZoneInfo("Asia/Seoul")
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


def _normalize(cond: dict) -> dict:
    """채점이 보지 않는 값을 뺀다.

    - `term`이 `specific`이 아니면 `year`·`semester`는 의미가 없다 (스키마: specific일 때만 필수).
    - `grade_level.basis`는 비교하지 않는다. 결정 사항: 스키마 §5-1은 판정이 basis와 무관하다고 본다
      (현재 학년이든 다음 학기 학년이든 `values`가 같으면 같은 조건)."""
    out = dict(cond)
    if "term" in out and out["term"] != "specific":
        out.pop("year", None)
        out.pop("semester", None)
    if out.get("type") == "grade_level":
        out.pop("basis", None)
    return out


def _select(record: dict, types: set[str], keep: Callable[[dict], dict] | None = None) -> frozenset:
    """조건 중 `types`에 해당하는 것의 정규형 집합.

    AnyOf는 그룹 구조를 유지하되 그룹 안에서 `types`가 아닌 조건은 뺀다 (빈 그룹은 버리고, 남은 그룹이
    없으면 이 필드와 무관한 OR이다)."""
    shape = (lambda c: keep(_normalize(c)) if keep else _normalize(c))
    out = set()
    for cond in record.get("conditions") or []:
        if "type" not in cond and "any_of" in cond:  # special_status도 any_of 키를 쓴다
            groups = [[shape(c) for c in g if c.get("type") in types] for g in cond["any_of"]]
            groups = [g for g in groups if g]
            if groups:
                out.add(("any_of", _canon(groups)))
        elif cond.get("type") in types:
            out.add(_canon(shape(cond)))
    return frozenset(out)


def _day(value) -> str | None:
    """날짜(KST 기준 `YYYY-MM-DD`). 시각이 있으면 한국 시각으로 바꾼 날짜 (`Z`도 처리), 시각대가 없으면 KST로 본다.
    날짜만 있으면 그대로."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) <= 10:
        return value
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return value[:10]
    dt = dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)
    d: date = dt.date()
    return d.isoformat()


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
    source_type: str = ""

    @property
    def key(self) -> str:
        return f"{self.source_type}/{self.source_id}" if self.source_type else self.source_id


@dataclass
class Report:
    labels: int = 0  # 채점 대상 라벨 수 (완료·application만)
    incomplete: list[tuple[str, str]] = field(default_factory=list)  # 미완료로 뺀 라벨
    excluded: list[tuple[str, str]] = field(default_factory=list)  # application이 아니라 뺀 라벨
    scored: int = 0
    missing_pred: list[tuple[str, str]] = field(default_factory=list)  # (source.type, source_id)
    extra_pred: list[tuple[str, str]] = field(default_factory=list)
    correct: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    wrong: dict[str, list[Case]] = field(default_factory=lambda: {f: [] for f in FIELDS})
    quotes_total: int = 0
    quotes_failed: int = 0
    quote_source: str = ""
    unparsed_notices: int = 0
    unparsed_items: int = 0
    structured_items: int = 0
    load_errors: list[tuple[pathlib.Path, str]] = field(default_factory=list)  # 읽지 못한 JSON
    keys: list[tuple[str, str]] = field(default_factory=list)  # 채점한 라벨 키 (source.type, source_id)
    run_stats: dict = field(default_factory=dict)  # 예측 폴더 _run.json (있으면)

    def accuracy(self, name: str) -> float:
        return self.correct[name] / self.labels if self.labels else 0.0

    @property
    def mean(self) -> float:
        return sum(self.accuracy(f) for f in FIELDS) / len(FIELDS)


Key = tuple[str, str]  # (source.type, source_id)


def _load_json_files(root: pathlib.Path, errors: list[tuple[pathlib.Path, str]] | None = None
                     ) -> dict[Key, dict]:
    """폴더의 JSON을 읽는다. 읽지 못한 파일은 건너뛰되 `errors`에 (경로, 이유)로 남긴다."""
    out: dict[Key, dict] = {}
    for path in sorted(root.rglob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            if errors is not None:
                errors.append((path, f"읽을 수 없음: {e}"))
            continue
        if not isinstance(doc, dict):
            if errors is not None:
                errors.append((path, "JSON 객체가 아님"))
            continue
        src = doc.get("source") or {}
        key = (str(src.get("type") or path.parent.name), str(src.get("source_id") or path.stem))
        out[key] = {"doc": doc, "path": path}
    return out


def _raw_quote_stats(preds: dict[Key, dict], labels: dict[Key, dict]) -> tuple[int, int]:
    """실행 통계가 없을 때: 예측의 quote를 정답셋 원문(.txt)과 직접 대조한다."""
    total = failed = 0
    for key, p in preds.items():
        label = labels.get(key)
        txt = label["path"].with_suffix(".txt") if label else None
        if not txt or not txt.exists():
            continue
        source = normalize_ws(txt.read_text(encoding="utf-8"))
        for _, q in collect_quotes(p["doc"]):
            total += 1
            failed += normalize_ws(q) not in source
    return total, failed


def label_status(doc: dict) -> str:
    """채점에 쓸 수 있는 라벨인가. 전체 스키마 라벨은 notice_type만 본다."""
    if goldset_label.is_goldset_label(doc):
        return goldset_label.label_status(doc)
    if doc.get("notice_type", "application") != "application":
        return goldset_label.EXCLUDED
    return goldset_label.COMPLETE


def split_labels(all_labels: dict[Key, dict]) -> tuple[dict[Key, dict], list[Key], list[Key]]:
    """(채점 대상, 미완료 키, 제외 키)."""
    usable: dict[Key, dict] = {}
    incomplete: list[Key] = []
    excluded: list[Key] = []
    for key, lab in all_labels.items():
        status = label_status(lab["doc"])
        if status == goldset_label.COMPLETE:
            usable[key] = lab
        elif status == goldset_label.INCOMPLETE:
            incomplete.append(key)
        else:
            excluded.append(key)
    return usable, sorted(incomplete), sorted(excluded)


def score(labels_dir: pathlib.Path, pred_dir: pathlib.Path) -> Report:
    load_errors: list[tuple[pathlib.Path, str]] = []
    all_labels = _load_json_files(labels_dir, load_errors)
    labels, incomplete, excluded = split_labels(all_labels)
    preds = _load_json_files(pred_dir, load_errors)
    report = Report(labels=len(labels), incomplete=incomplete, excluded=excluded,
                    load_errors=load_errors)
    report.keys = sorted(labels)
    report.missing_pred = sorted(set(labels) - set(preds))
    report.extra_pred = sorted(set(preds) - set(all_labels))
    for key, lab in labels.items():
        stype, sid = key
        pred = preds.get(key)
        if pred is None:
            for f in FIELDS:  # 예측이 없으면 틀린 것으로 센다
                report.wrong[f].append(Case(sid, extract(lab["doc"], f), "(예측 없음)", stype))
            continue
        report.scored += 1
        if pred["doc"].get("notice_type", "application") != "application":
            for f in FIELDS:  # 신청 공고로 읽지 못했으면 5필드 모두 오답 (예측 없음과 같게)
                report.wrong[f].append(Case(
                    sid, extract(lab["doc"], f), f"(notice_type={pred['doc'].get('notice_type')})", stype))
            continue
        for f in FIELDS:
            want, got = extract(lab["doc"], f), extract(pred["doc"], f)
            if want == got:
                report.correct[f] += 1
            else:
                report.wrong[f].append(Case(sid, want, got, stype))
        d = pred["doc"]
        un = len(d.get("unparsed") or [])
        report.unparsed_notices += 1 if un else 0
        report.unparsed_items += un
        report.structured_items += len(d.get("conditions") or []) + un

    stats_file = pred_dir / "_run.json"
    if stats_file.exists():
        stats = json.loads(stats_file.read_text(encoding="utf-8"))
        report.run_stats = stats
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


def _plain(v):
    return json.loads(_fmt(v))


def to_json(r: Report) -> dict:
    """채점 결과를 그래프·표에 쓰기 좋은 dict로 (회차 비교·공고별 정오답)."""
    wrong_keys = {f: {(c.source_type, c.source_id) for c in r.wrong[f]} for f in FIELDS}
    run = {k: r.run_stats[k] for k in ("model", "mock", "counts", "usage", "cost_usd")
           if k in r.run_stats}
    return {
        "labels": r.labels,
        "scored": r.scored,
        "fields": {f: {"correct": r.correct[f], "total": r.labels, "accuracy": r.accuracy(f)}
                   for f in FIELDS},
        "mean": r.mean,
        "quotes": {"total": r.quotes_total, "failed": r.quotes_failed},
        "unparsed": {"notices": r.unparsed_notices, "items": r.unparsed_items,
                     "structured_items": r.structured_items},
        "missing_pred": ["/".join(k) for k in r.missing_pred],
        "incomplete_labels": ["/".join(k) for k in r.incomplete],
        "excluded_labels": ["/".join(k) for k in r.excluded],
        "run": run,
        "notices": [{"source_type": st, "source_id": sid,
                     "fields": {f: (st, sid) not in wrong_keys[f] for f in FIELDS}}
                    for st, sid in r.keys],
        "wrong": {f: [{"source_type": c.source_type, "source_id": c.source_id,
                       "label": _plain(c.label), "pred": _plain(c.pred)} for c in r.wrong[f]]
                  for f in FIELDS},
    }


def format_report(r: Report, *, max_cases: int = 10) -> str:
    head = (f"라벨 {r.labels}건 · 예측 매칭 {r.scored}건 · 예측 없음 {len(r.missing_pred)}건 · "
            f"라벨 없는 예측 {len(r.extra_pred)}건")
    lines = [head]
    if r.load_errors:
        lines.append(f"읽지 못한 JSON {len(r.load_errors)}건 (채점에서 빠졌다 — 고치기 전엔 정확도를 믿지 말 것)")
        lines += [f"  {p}: {why}" for p, why in r.load_errors]
    if r.incomplete or r.excluded:
        lines.append(f"채점에서 뺀 라벨: 미완료 {len(r.incomplete)}건 · 제외(application 아님) "
                     f"{len(r.excluded)}건")
        if r.incomplete:
            lines.append("  미완료: " + ", ".join("/".join(k) for k in r.incomplete[:20]))
        if r.excluded:
            lines.append("  제외: " + ", ".join("/".join(k) for k in r.excluded[:20]))
    lines += ["", "필드별 정확도 (공고 단위)"]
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
        lines.append(f"예측 없는 라벨: {', '.join('/'.join(k) for k in r.missing_pred[:20])}")
    for f in FIELDS:
        if r.wrong[f]:
            lines += ["", f"[{f}] 틀린 사례 {len(r.wrong[f])}건"]
            for c in r.wrong[f][:max_cases]:
                lines.append(f"  - {c.key}\n      정답: {_fmt(c.label)}\n      예측: {_fmt(c.pred)}")
            if len(r.wrong[f]) > max_cases:
                lines.append(f"  … 외 {len(r.wrong[f]) - max_cases}건")
    return "\n".join(lines)


def summarize(value) -> str:
    """사람이 읽는 한 줄 요약 (불일치 목록용)."""
    text = _fmt(value)
    return "없음" if text in ("[]", '[null, null]') else text


@dataclass
class Disagreement:
    field: str
    key: Key
    a: str
    b: str


@dataclass
class AgreeReport:
    compared: int = 0
    only_a: list[Key] = field(default_factory=list)
    only_b: list[Key] = field(default_factory=list)
    skipped: list[tuple[Key, str]] = field(default_factory=list)  # (키, 이유)
    load_errors: list[tuple[pathlib.Path, str]] = field(default_factory=list)
    agree: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    diffs: list[Disagreement] = field(default_factory=list)


def agree(a_dir: pathlib.Path, b_dir: pathlib.Path) -> AgreeReport:
    """두 라벨러의 라벨을 5필드별로 비교 (labeling-guide §5-3). 둘 다 완료·application인 공고만 비교."""
    errors: list[tuple[pathlib.Path, str]] = []
    a_all, b_all = _load_json_files(a_dir, errors), _load_json_files(b_dir, errors)
    report = AgreeReport(only_a=sorted(set(a_all) - set(b_all)), only_b=sorted(set(b_all) - set(a_all)),
                         load_errors=errors)
    for key in sorted(set(a_all) & set(b_all)):
        a, b = a_all[key]["doc"], b_all[key]["doc"]
        sa, sb = label_status(a), label_status(b)
        ta, tb = a.get("notice_type", "application"), b.get("notice_type", "application")
        if ta != tb:  # 한쪽은 신청 공고, 한쪽은 아니라는 판단 차이 — 5필드 모두 불일치로 센다
            report.compared += 1
            for f in FIELDS:
                report.diffs.append(Disagreement(f, key, f"(notice_type={ta})", f"(notice_type={tb})"))
            continue
        if sa != goldset_label.COMPLETE or sb != goldset_label.COMPLETE:
            detail = ", ".join(f"{n}={s}" for n, s in (("A", sa), ("B", sb)))
            if goldset_label.EXCLUDED in (sa, sb):
                why = "제외(application 아님)"
            elif goldset_label.COMPLETE in (sa, sb):
                why = "한쪽만 완료: " + detail
            else:
                why = "둘 다 미완료: " + detail
            report.skipped.append((key, why))
            continue
        report.compared += 1
        for f in FIELDS:
            va, vb = extract(a, f), extract(b, f)
            if va == vb:
                report.agree[f] += 1
            else:
                report.diffs.append(Disagreement(f, key, summarize(va), summarize(vb)))
    return report


def format_agree(r: AgreeReport) -> str:
    one_sided = sum(why.startswith("한쪽만 완료") for _, why in r.skipped)
    both_inc = sum(why.startswith("둘 다 미완료") for _, why in r.skipped)
    head = (f"비교 {r.compared}건 · A만 {len(r.only_a)}건 · B만 {len(r.only_b)}건 · "
            f"비교 제외 {len(r.skipped)}건 (한쪽만 완료 {one_sided}건 · 둘 다 미완료 {both_inc}건 · "
            f"application 아님 {len(r.skipped) - one_sided - both_inc}건)")
    lines = [head]
    if r.load_errors:
        lines.append(f"읽지 못한 JSON {len(r.load_errors)}건")
        lines += [f"  {p}: {why}" for p, why in r.load_errors]
    lines += ["", "필드별 일치 (공고 단위)"]
    for f in FIELDS:
        lines.append(f"  {f}: {r.agree[f]}/{r.compared}")
    lines.append(f"불일치 {len(r.diffs)}건")
    for f in FIELDS:
        rows = [d for d in r.diffs if d.field == f]
        if rows:
            lines += ["", f"[{f}] 불일치 {len(rows)}건"]
            for d in rows:
                lines.append(f"  - {'/'.join(d.key)}\n      A: {d.a}\n      B: {d.b}")
    if r.skipped:
        lines += ["", "비교 제외"] + [f"  - {'/'.join(k)}: {why}" for k, why in r.skipped]
    for name, keys in (("A에만 있음", r.only_a), ("B에만 있음", r.only_b)):
        if keys:
            lines += ["", f"{name}: " + ", ".join("/".join(k) for k in keys)]
    return "\n".join(lines)
