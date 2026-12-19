"""LLM 출력 후처리 (docs `tech/structuring.md` §4).

0. 평평한 LLM 출력을 원 스키마 레코드로 변환 (`flat.flat_to_record`; 타입에 안 맞는 필드가 채워진 조건은 `unparsed`).
   그룹이 하나뿐인 `any_of`(스키마는 2개 이상)는 그 그룹의 조건들(AND)로 푼다 — 뜻이 같다.
1. JSON 파싱, `source`·`schema_version`은 공고 정보로 덮어쓴다 (모델 출력을 믿지 않는다).
2. 근거 `quote`가 원문(공백 정규화)에 없거나 너무 짧은(공백 제외 6자 미만) 조건·규칙·자가확인, quote 안에
   기준값(숫자·금액·비율·날짜)이 나타나지 않는 항목, 목록에 없는 학과 코드를 쓴 조건은 그 항목을 빼고
   `unparsed`(근거 null, 원래 quote는 text에)로 옮긴다. 일정·유형의 근거가 틀리면 그 항목은 버리고 `unparsed`에 적는다.
3. 원 스키마 검증(`parse_record`와 같은 검증). 조건·자가확인 하나만 어긋나면 그 항목만 `unparsed`로 옮기고,
   그 밖의 어긋남이면 레코드 전체가 무효 → `invalid_output`.
3-1. 한국장학재단(`kosaf_api`) 신청 공고의 `schedule`은 LLM 출력 대신 `모집시작일`·`모집종료일` 칸에서 직접 만든다.
4. `stop_reason`: `refusal` → `refusal`, `max_tokens` → `truncated`.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sejong_pipeline.schema.departments import load_departments
from sejong_pipeline.schema.validate import (
    _def_errors,
    _validator,
    condition_errors,
    normalize_ws,
    parse_record,
)
from sejong_pipeline.structuring.flat import flat_to_record
from sejong_pipeline.structuring.quote_values import (
    MIN_QUOTE_CHARS,
    schedule_problems,
    significant_len,
    value_problems,
)
from sejong_pipeline.structuring.types import LlmResult, Notice

REASON_INVALID = "invalid_output"
REASON_REFUSAL = "refusal"
REASON_TRUNCATED = "truncated"
REASON_NOT_APPLICATION = "not_application"
NO_CONDITIONS_TEXT = "자격요건이 추출되지 않음 — 원문 확인 필요"


@dataclass
class Outcome:
    ok: bool
    record: dict | None = None
    reason: str | None = None  # 실패 사유 (notices.status_reason) 또는 not_application
    detail: str = ""
    moved: list[str] = field(default_factory=list)  # unparsed로 옮긴 항목 설명
    quotes_total: int = 0
    quotes_failed: int = 0

    @property
    def hidden(self) -> bool:
        return self.ok and self.reason == REASON_NOT_APPLICATION


def _quote_in(quote, haystack: str) -> bool:
    return (isinstance(quote, str) and significant_len(quote) >= MIN_QUOTE_CHARS
            and normalize_ws(quote) in haystack)


def _evidence_ok(ev, haystack: str) -> bool:
    return isinstance(ev, dict) and _quote_in(ev.get("quote"), haystack)


def _all_quotes(node) -> list:
    """항목 안의 모든 evidence.quote (AnyOf 안쪽 조건·중복 규칙 포함)."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "evidence" and isinstance(v, dict):
                found.append(v.get("quote"))
            else:
                found += _all_quotes(v)
    elif isinstance(node, list):
        for v in node:
            found += _all_quotes(v)
    return found


def _evidenced_nodes(node) -> list[tuple[dict, str]]:
    """`evidence.quote`를 가진 모든 안쪽 항목 `(항목, quote)` (AnyOf 안쪽 조건·중복 규칙 포함)."""
    found: list[tuple[dict, str]] = []
    if isinstance(node, dict):
        ev = node.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("quote"), str):
            found.append((node, ev["quote"]))
        for k, v in node.items():
            if k != "evidence":
                found += _evidenced_nodes(v)
    elif isinstance(node, list):
        for v in node:
            found += _evidenced_nodes(v)
    return found


def _describe(item: dict, label: str) -> str:
    body = {k: v for k, v in item.items() if k != "evidence"}
    return f"{label} (원문 근거 검증 실패, 확인 필요): {json.dumps(body, ensure_ascii=False)}"


def _unknown_department(item) -> bool:
    if not isinstance(item, dict):
        return False
    known = load_departments()
    conds = item.get("any_of")
    flat = [c for g in conds for c in g] if isinstance(conds, list) and all(
        isinstance(g, list) for g in conds) else [item]
    return any(isinstance(c, dict) and c.get("type") == "department"
               and any(code not in known for code in c.get("include", []))
               for c in flat)


def _count_quotes(doc: dict) -> int:
    return len([q for q in _all_quotes(doc) if q is not None])


def sanitize(doc: dict, haystack: str) -> tuple[dict, list[str], int, int]:
    """근거·학과 코드 검사. `(문서, 옮긴 항목 설명, quote 총수, 실패 수)`."""
    doc = copy.deepcopy(doc)
    moved: list[str] = []
    if not isinstance(doc.get("unparsed"), list):
        doc["unparsed"] = []
    unparsed = doc["unparsed"]
    total = _count_quotes(doc)
    failed = 0

    # unparsed 자체: 근거가 틀리면 근거만 비운다 (항목은 유지)
    for u in unparsed:
        if (isinstance(u, dict) and isinstance(u.get("evidence"), dict)
                and not _evidence_ok(u["evidence"], haystack)):
            u["evidence"] = None
            failed += 1

    def keep(items, label, own_only=False):
        nonlocal failed
        kept = []
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                kept.append(it)
                continue
            quotes = ([(it.get("evidence") or {}).get("quote")] if own_only
                      else _all_quotes(it))
            bad = [q for q in quotes if not _quote_in(q, haystack)]
            nodes = ([(it, quotes[0])] if own_only and isinstance(quotes[0], str)
                     else [] if own_only else _evidenced_nodes(it))
            wrong = []  # quote는 원문에 있지만 기준값이 quote에 없는 것
            for node, quote in nodes:
                if _quote_in(quote, haystack):
                    found = (schedule_problems if label == "일정" else value_problems)(node, quote)
                    if found:
                        wrong.append((quote, found))
            if bad or wrong or (label == "조건" and _unknown_department(it)):
                failed += len(bad) + len(wrong)
                if bad:
                    why = ""
                elif wrong:
                    why = (" (근거 quote에 기준값이 없음: "
                           + "; ".join(f"{', '.join(f)} ← \"{q}\"" for q, f in wrong) + ")")
                else:
                    why = " (학과 코드 목록에 없음)"
                unparsed.append({"text": _describe(it, label) + why, "evidence": None})
                moved.append(f"{label}:{it.get('type', 'any_of')}")
            else:
                kept.append(it)
        return kept

    if isinstance(doc.get("conditions"), list):
        doc["conditions"] = keep(doc["conditions"], "조건")
    if isinstance(doc.get("self_checks"), list):
        doc["self_checks"] = keep(doc["self_checks"], "자가확인")
    # 유형 안의 중복 규칙은 규칙 단위로 먼저 옮기고, 유형은 자기 근거만 본다
    for tr in doc.get("tracks", []) if isinstance(doc.get("tracks"), list) else []:
        if isinstance(tr, dict) and isinstance(tr.get("duplicate_rules"), list):
            tr["duplicate_rules"] = keep(tr["duplicate_rules"], "중복규칙")
    for key, label in (("schedule", "일정"), ("tracks", "유형")):
        if isinstance(doc.get(key), list):
            doc[key] = keep(doc[key], label, own_only=True)
    return doc, moved, total, failed


def _fix_by_schema(doc: dict, moved: list[str]) -> tuple[dict, list[str]]:
    """조건·자가확인 단위 스키마 위반은 그 항목만 `unparsed`로 옮기고, 남은 오류 목록을 돌려준다."""
    errors = list(_validator("eligibility").iter_errors(doc))
    bad: dict[str, set[int]] = {"conditions": set(), "self_checks": set()}
    for e in errors:
        path = list(e.path)
        if len(path) >= 2 and path[0] in bad and isinstance(path[1], int):
            bad[path[0]].add(path[1])
    if any(bad.values()):
        doc = copy.deepcopy(doc)
        for key, label in (("conditions", "조건"), ("self_checks", "자가확인")):
            items = doc[key]
            keep = []
            for i, it in enumerate(items):
                if i in bad[key]:
                    doc.setdefault("unparsed", []).append(
                        {"text": _describe(it, label).replace("원문 근거 검증 실패", "스키마 검증 실패")
                         if isinstance(it, dict) else f"{label} (스키마 검증 실패)", "evidence": None})
                    moved.append(f"{label}:스키마")
                else:
                    keep.append(it)
            doc[key] = keep
    return doc, moved


def unwrap_single_group_any_of(doc: dict) -> list[str]:
    """그룹이 하나뿐인 `any_of`는 OR가 아니라 그 그룹 조건들의 AND와 같다. 스키마(`minItems: 2`)에 걸려
    조건이 통째로 `unparsed`로 가지 않게 그룹 안 조건으로 푼다. 바꾼 설명을 돌려준다."""
    conds = doc.get("conditions")
    if not isinstance(conds, list):
        return []
    out, moved = [], []
    for c in conds:
        groups = c.get("any_of") if isinstance(c, dict) and "type" not in c else None
        if (isinstance(groups, list) and len(groups) == 1 and isinstance(groups[0], list)
                and groups[0] and all(isinstance(m, dict) for m in groups[0])):
            out.extend(groups[0])
            moved.append("조건:any_of(그룹 1개 → AND)")
        else:
            out.append(c)
    doc["conditions"] = out
    return moved


_FAILED_COND = re.compile(
    r"^조건 \(원문 근거 검증 실패, 확인 필요\): (\{.*\}) \(근거 quote에 기준값이 없음: (.*)\)$", re.DOTALL)
_SCHEMA_FAILED_COND = re.compile(r"^조건 \(스키마 검증 실패, 확인 필요\): (\{.*\})$", re.DOTALL)
_FAILED_STEP = re.compile(
    r"^일정 \(원문 근거 검증 실패, 확인 필요\): (\{.*\}) \(근거 quote에 기준값이 없음: (.*)\)$", re.DOTALL)
_QUOTE_IN_REASON = re.compile(r'← "([^"]*)"')


def _restorable_members(body, haystack: str) -> list[dict] | None:
    """스키마 검증으로 밀려난 "그룹 하나짜리 any_of"의 조건들 (각 조건이 자기 quote·기준값·타입 정의를 모두
    통과할 때만)."""
    groups = body.get("any_of") if isinstance(body, dict) and "type" not in body else None
    if not (isinstance(groups, list) and len(groups) == 1 and isinstance(groups[0], list) and groups[0]):
        return None
    for m in groups[0]:
        if not isinstance(m, dict) or "type" not in m:  # 안쪽 any_of는 그 안 조건의 값을 따로 못 보므로 복원 안 함
            return None
        quote = (m.get("evidence") or {}).get("quote")
        if (not _quote_in(quote, haystack) or value_problems(m, quote) or _unknown_department(m)
                or condition_errors(m, "$")):
            return None
    return groups[0]


def restore_failed_conditions(doc: dict, haystack: str) -> list[str]:
    """저장된 레코드의 `unparsed`에서 밀려난 조건을 지금 규칙으로 다시 판단해 통과하면 `conditions`로 되돌린다
    (API 호출 없음). 복원한 설명을 돌려준다.
    - "기준값이 없음"으로 밀려난 단일 조건 (quote가 하나뿐인 단순 조건만)
    - 스키마 검증으로 밀려난 그룹 하나짜리 `any_of` → 그룹 안 조건들 (`unwrap_single_group_any_of`와 같은 뜻)"""
    restored: list[str] = []
    unparsed = doc.get("unparsed")
    if not isinstance(unparsed, list) or not isinstance(doc.get("conditions"), list):
        return restored
    rest = []
    for u in unparsed:
        text = u.get("text") if isinstance(u, dict) else None
        m = _FAILED_COND.match(text) if isinstance(text, str) else None
        quotes = _QUOTE_IN_REASON.findall(m[2]) if m else []
        try:
            body = json.loads(m[1]) if m else None
        except json.JSONDecodeError:
            body = None
        if (isinstance(body, dict) and "type" in body and len(set(quotes)) == 1
                and _quote_in(quotes[0], haystack)):
            item = {**body, "evidence": {"quote": quotes[0]}}
            if not value_problems(item, quotes[0]) and not _unknown_department(item):
                doc["conditions"].append(item)
                restored.append(f"조건:{body.get('type')}")
                continue
        sm = _SCHEMA_FAILED_COND.match(text) if isinstance(text, str) else None
        try:
            members = _restorable_members(json.loads(sm[1]), haystack) if sm else None
        except json.JSONDecodeError:
            members = None
        if members:
            doc["conditions"].extend(members)
            restored += [f"조건:{c.get('type')}(any_of 그룹 1개)" for c in members]
            continue
        rest.append(u)
    doc["unparsed"] = rest
    return restored


def restore_failed_schedule(doc: dict, haystack: str) -> list[str]:
    """`unparsed`에서 "기준값이 없음"으로 밀려난 일정 단계를 지금 날짜 검사로 다시 판단해 통과하면 되돌린다
    (API 호출 없음). 일정이 다 밀려나 넣어 둔 "날짜 없는 자리표시 단계"와 메모는 복원되면 뺀다."""
    unparsed = doc.get("unparsed")
    if (not isinstance(unparsed, list) or not isinstance(doc.get("schedule"), list)
            or (doc.get("source") or {}).get("type") == "kosaf_csv"):  # 장학재단 일정은 코드가 만든다
        return []
    back, rest = [], []
    for u in unparsed:
        text = u.get("text") if isinstance(u, dict) else None
        m = _FAILED_STEP.match(text) if isinstance(text, str) else None
        quotes = _QUOTE_IN_REASON.findall(m[2]) if m else []
        try:
            body = json.loads(m[1]) if m else None
        except json.JSONDecodeError:
            body = None
        step = {**body, "evidence": {"quote": quotes[0]}} if isinstance(body, dict) and len(set(quotes)) == 1 else None
        if (step is not None and _quote_in(quotes[0], haystack) and not schedule_problems(body, quotes[0])
                and not _def_errors("ScheduleStep", step, "$")):  # 스키마에 안 맞는 단계는 복원하지 않는다
            back.append(step)
            continue
        rest.append(u)
    if not back:
        return []
    placeholder = [s for s in doc["schedule"] if isinstance(s, dict) and not s.get("start")
                   and not s.get("end") and (s.get("evidence") or {}).get("source_field") == "제목"]
    if placeholder and len(placeholder) == len(doc["schedule"]):
        doc["schedule"] = []
        rest = [u for u in rest if not (isinstance(u, dict) and u.get("text") == _SCHEDULE_MISSING)]
    doc["schedule"] = [*doc["schedule"], *back]
    doc["unparsed"] = rest
    return [f"일정:{s.get('step')}" for s in back]


def _strip_fence(text: str) -> str:
    """구조화 출력을 끈 경로(`LLM_STRUCTURED_OUTPUT=false`)에서 모델이 붙이는 ```json 펜스를 벗긴다."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0] if t.rstrip().endswith("```") else t
    return t


def _extract_json(text: str):
    """펜스를 벗기고, 그래도 안 읽히면 첫 `{`부터 JSON 객체 하나만 읽는다 (앞뒤 잡문 무시)."""
    t = _strip_fence(text)
    try:
        return json.loads(t)
    except json.JSONDecodeError as first:
        start = t.find("{")
        if start < 0:
            raise
        try:
            return json.JSONDecoder().raw_decode(t[start:])[0]
        except json.JSONDecodeError:
            raise first from None


_KOSAF_PERIOD_MISSING = "모집 기간 정보 없음 — 원문 확인"


def _kosaf_field(body: str, name: str) -> tuple[str, str] | None:
    """본문의 `이름: 값` 줄에서 `(정규화한 줄, YYYY-MM-DD)`. 날짜가 아니면 None."""
    for line in body.splitlines():
        key, sep, val = normalize_ws(line).partition(":")
        if sep and key.strip() == name:
            val = val.strip()
            try:
                return f"{name}: {val}", date.fromisoformat(val[:10]).isoformat()
            except ValueError:
                return None
    return None


def apply_kosaf_schedule(doc: dict, notice: Notice) -> list[str]:
    """한국장학재단 공고는 LLM의 `schedule`을 버리고 `모집시작일`·`모집종료일` 칸으로 직접 만든다 (spec §8).
    옮긴(추가한) 항목 설명을 돌려준다."""
    start = _kosaf_field(notice.body_text, "모집시작일")
    end = _kosaf_field(notice.body_text, "모집종료일")
    if not (start or end):
        doc["schedule"] = [{"step": "모집", "is_deadline": False,
                            "evidence": {"quote": notice.title, "source_field": "상품명"}}]
        doc.setdefault("unparsed", []).append({"text": _KOSAF_PERIOD_MISSING, "evidence": None})
        return ["일정:모집 기간 없음"]
    quote, field_name = (end[0], "모집종료일") if end else (start[0], "모집시작일")
    step: dict = {"step": "모집"}
    if start:
        step["start"] = start[1]
    if end:
        step["end"] = end[1]
    step["is_deadline"] = bool(end)
    step["evidence"] = {"quote": quote, "source_field": field_name}
    doc["schedule"] = [step]
    return []


ALL_FIELDS = frozenset(
    _validator("eligibility").schema["$defs"]["DepartmentCondition"]["properties"]["fields"]
    ["items"]["enum"])
_SCHEDULE_MISSING = "일정 정보 없음 — 원문 확인"
_TRACKS_MISSING = "장학 유형·금액 정보 없음 — 원문 확인"
KST = ZoneInfo("Asia/Seoul")


def drop_all_field_departments(doc: dict) -> list[str]:
    """`fields`가 계열 전체이고 `include`가 없는 학과 조건 = "계열 제한 없음" → 조건을 뺀다.
    일부 계열만 빠진 조건은 유지한다. 뺀 조건 설명을 돌려준다."""
    conds = doc.get("conditions")
    if not isinstance(conds, list):
        return []
    kept, dropped = [], []
    for c in conds:
        if (isinstance(c, dict) and c.get("type") == "department" and not c.get("include")
                and isinstance(c.get("fields"), list) and set(c["fields"]) >= ALL_FIELDS):
            dropped.append("조건:department(전 계열=제한 없음)")
        else:
            kept.append(c)
    doc["conditions"] = kept
    return dropped


def normalize_schedule_start(doc: dict) -> list[str]:
    """`start`는 스키마상 날짜만 받는다(`end`만 시각 허용). 모델이 `2019-04-24T10:00:00+09:00`처럼 시각을 붙이면
    레코드 전체가 무효가 되므로 KST 날짜로 바꾼다. 읽을 수 없는 값은 그대로 둔다 (검증이 거른다)."""
    moved: list[str] = []

    def fix(steps):
        if not isinstance(steps, list):
            return
        for step in steps:
            v = step.get("start") if isinstance(step, dict) else None
            if not isinstance(v, str) or "T" not in v:
                continue
            try:
                dt = datetime.fromisoformat(v)
            except ValueError:
                continue
            step["start"] = (dt.astimezone(KST) if dt.tzinfo else dt).date().isoformat()
            moved.append("일정:시작 시각 제거")

    fix(doc.get("schedule"))
    for track in doc.get("tracks") or []:
        if isinstance(track, dict):
            fix(track.get("schedule"))
    return moved


def fill_missing_required(doc: dict, notice: Notice, *, model_gave_no_tracks: bool = False) -> list[str]:
    """신청 공고인데 필수 값이 비었을 때 스키마가 허용하는 값으로 채운다 (무효 대신 확인 필요 표시).
    - `apply_route` 누락: 스키마에 "모름" 값이 없다. 한국장학재단 → `institution`, 교내(`internal`) → `school`,
      그 밖에는 추측하지 않고 그대로 둔다 (검증 실패).
    - `schedule`이 비었을 때(한국장학재단 아님; 모델이 빈 배열로 냈거나 근거 검증에서 다 탈락): 제목을 근거로 한
      날짜 없는 단계 하나 + `unparsed` 메모. 근거 없는 날짜는 만들지 않는다.
    - 모델이 `tracks`를 비워 냈을 때(`model_gave_no_tracks`): 제목을 근거로 금액·성격 `unknown`인 유형 하나 + `unparsed` 메모.
    - `self_checks`·`documents` 누락 → `[]`."""
    moved: list[str] = []
    for key in ("self_checks", "documents"):  # 필수 배열이 아예 없으면 빈 배열 (모델이 빈 값을 생략한 경우)
        if key not in doc:
            doc[key] = []
    if doc.get("notice_type") != "application":
        return moved
    if not doc.get("apply_route"):
        if notice.source == "kosaf_api":
            doc["apply_route"] = "institution"
        elif doc.get("category") == "internal":
            doc["apply_route"] = "school"
    if model_gave_no_tracks and not doc.get("tracks"):
        # 신청 공고는 유형 1개 이상 필수. 모델이 유형을 아예 비워 냈을 때만 "모름" 자리표시 + 메모.
        # 근거 검사에서 금액이 어긋나 빠진 경우는 채우지 않는다 (지어낸 금액 → 레코드 무효로 확인 필요)
        doc["tracks"] = [{"amount": {"kind": "unknown"}, "nature": "unknown", "duplicate_rules": [],
                          "evidence": {"quote": notice.title, "source_field": "제목"}}]
        doc.setdefault("unparsed", []).append({"text": _TRACKS_MISSING, "evidence": None})
        moved.append("유형:없음")
    if notice.source != "kosaf_api" and not doc.get("schedule"):
        doc["schedule"] = [{"step": "모집", "is_deadline": False,
                            "evidence": {"quote": notice.title, "source_field": "제목"}}]
        doc.setdefault("unparsed", []).append({"text": _SCHEDULE_MISSING, "evidence": None})
        moved.append("일정:없음")
    return moved


def process(notice: Notice, result: LlmResult, haystack: str) -> Outcome:
    """LLM 결과 → 저장할 레코드 또는 실패 사유. `haystack`은 공백 정규화한 원문."""
    if result.stop_reason == "refusal":
        return Outcome(False, reason=REASON_REFUSAL, detail="모델이 응답을 거절함")
    if result.stop_reason == "max_tokens":
        return Outcome(False, reason=REASON_TRUNCATED, detail="출력이 max_tokens에서 잘림")
    if not result.record_json:
        return Outcome(False, reason=REASON_INVALID, detail="빈 출력")
    try:
        doc = _extract_json(result.record_json)
    except json.JSONDecodeError as e:
        return Outcome(False, reason=REASON_INVALID, detail=f"JSON 파싱 실패: {e}")
    if not isinstance(doc, dict):
        return Outcome(False, reason=REASON_INVALID, detail="최상위가 객체가 아님")

    source = {"type": notice.record_source_type, "source_id": notice.source_id,
              **({"url": notice.url} if notice.url and notice.url.startswith("http") else {})}
    try:  # 평평한 출력 → 원 스키마 레코드 (바꿀 수 없는 항목은 unparsed). 이후는 기존 검증 그대로
        doc = flat_to_record(doc, source)
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        return Outcome(False, reason=REASON_INVALID, detail=f"평평한 출력 변환 실패: {e}"[:500])
    model_gave_no_tracks = not doc.get("tracks")
    start_fixed = [*normalize_schedule_start(doc), *unwrap_single_group_any_of(doc)]
    doc, moved, total, failed = sanitize(doc, haystack)
    moved = [*start_fixed, *moved, *drop_all_field_departments(doc),
             *fill_missing_required(doc, notice, model_gave_no_tracks=model_gave_no_tracks)]
    if notice.source == "kosaf_api" and doc.get("notice_type") == "application":
        moved = [*moved, *apply_kosaf_schedule(doc, notice)]
    doc, moved = _fix_by_schema(doc, moved)
    if doc.get("notice_type") == "application" and not doc.get("conditions") \
            and not doc.get("unparsed"):
        # 조건이 하나도 없는 신청 공고를 그대로 게시하면 "누구나 지원 가능"으로 보인다 → 확인 필요로 표시
        doc["unparsed"] = [{"text": NO_CONDITIONS_TEXT, "evidence": None}]
        moved = [*moved, "자격요건 없음"]
    try:
        parse_record(doc)
    except ValueError as e:
        return Outcome(False, reason=REASON_INVALID, detail=str(e)[:500], moved=moved,
                       quotes_total=total, quotes_failed=failed)
    if doc.get("notice_type") != "application":
        return Outcome(True, doc, REASON_NOT_APPLICATION, "LLM이 신청 공고가 아니라고 분류", moved,
                       total, failed)
    return Outcome(True, doc, moved=moved, quotes_total=total, quotes_failed=failed)
