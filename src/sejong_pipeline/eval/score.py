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
라벨과 예측은 `(source.type, source.source_id)`(없으면 폴더 이름·파일 이름)로 짝짓는다. 비교에서 `evidence`는 본다고 하지 않는다.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from dataclasses import dataclass, field

from sejong_pipeline.schema import goldset_label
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


def _select(record: dict, types: set[str], keep: Callable[[dict], dict] | None = None) -> frozenset:
    """조건 중 `types`에 해당하는 것의 정규형 집합.

    AnyOf는 그룹 구조를 유지하되 그룹 안에서 `types`가 아닌 조건은 뺀다 (빈 그룹은 버리고, 남은 그룹이
    없으면 이 필드와 무관한 OR이다)."""
    shape = (lambda c: keep(c) if keep else c)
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

    def accuracy(self, name: str) -> float:
        return self.correct[name] / self.labels if self.labels else 0.0

    @property
    def mean(self) -> float:
        return sum(self.accuracy(f) for f in FIELDS) / len(FIELDS)


Key = tuple[str, str]  # (source.type, source_id)


def _load_json_files(root: pathlib.Path) -> dict[Key, dict]:
    out: dict[Key, dict] = {}
    for path in sorted(root.rglob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict):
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
    all_labels = _load_json_files(labels_dir)
    labels, incomplete, excluded = split_labels(all_labels)
    preds = _load_json_files(pred_dir)
    report = Report(labels=len(labels), incomplete=incomplete, excluded=excluded)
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
    lines = [head]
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
    agree: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    diffs: list[Disagreement] = field(default_factory=list)


def agree(a_dir: pathlib.Path, b_dir: pathlib.Path) -> AgreeReport:
    """두 라벨러의 라벨을 5필드별로 비교 (labeling-guide §5-3). 둘 다 완료·application인 공고만 비교."""
    a_all, b_all = _load_json_files(a_dir), _load_json_files(b_dir)
    report = AgreeReport(only_a=sorted(set(a_all) - set(b_all)), only_b=sorted(set(b_all) - set(a_all)))
    for key in sorted(set(a_all) & set(b_all)):
        a, b = a_all[key]["doc"], b_all[key]["doc"]
        sa, sb = label_status(a), label_status(b)
        if a.get("notice_type") != b.get("notice_type"):
            report.skipped.append((key, f"notice_type 다름: {a.get('notice_type')} / {b.get('notice_type')}"))
            continue
        if sa != goldset_label.COMPLETE or sb != goldset_label.COMPLETE:
            why = "제외(application 아님)" if sa == goldset_label.EXCLUDED else \
                "미완료: " + ", ".join(f"{n}={s}" for n, s in (("A", sa), ("B", sb)))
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
    head = (f"비교 {r.compared}건 · A만 {len(r.only_a)}건 · B만 {len(r.only_b)}건 · "
            f"비교 제외 {len(r.skipped)}건")
    lines = [head]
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
