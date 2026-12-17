"""평평한 LLM 출력 ↔ 원 스키마 v1 레코드 변환 (`tech/structuring.md` §3).

모델은 `anyOf` 없는 평평한 객체(`FlatCondition` 등)로 낸다. `flat_to_record`가 그것을 원 스키마 레코드로 바꾸고,
그 뒤는 기존 후처리(`postprocess.process` → quote 검증 → `parse_record`)를 그대로 거친다.

평평한 모양 (원 스키마와 다른 점):
- 최상위: `schema_version`·`source`는 모델이 내지 않는다 (코드가 채운다). `target_term` → `target_year`·`target_semester`.
- 근거: `evidence: {quote, source_field}` → 항목 안의 `quote`·`source_field`.
- 조건: `type`(12종 + `any_of`) 하나의 객체. 값 필드는 타입이 공유한다:
  `tags`(enrollment.statuses · special_status.any_of · department.fields · university.types, 값이 겹치지 않는 enum),
  `names`(department.include · university.regions · residence.regions `"시도 시군구"`),
  `basis`(grade_level.basis · income.basis · residence.basis · credits.scope).
  예외는 `overrides_final_year`·`overrides_five_year`(`{min?, max?, values?}`), OR 묶음은 `groups`.
- 중복 규칙: `type` + `min_ratio`·`names`·`max_krw`·`text`.

**타입에 허용되지 않은 필드가 채워져 있으면** 그 조건·규칙은 변환하지 않고 `unparsed`로 보낸다
(모델이 엉뚱한 필드에 값을 넣은 경우 — 잘못된 "지원 가능"보다 "확인 필요"가 낫다).
"""

from __future__ import annotations

import json

# 평평한 필드 → 원 스키마 필드. `type`·근거(`quote`·`source_field`)·`overrides_*`·`groups`는 따로 처리한다.
CONDITION_FIELDS: dict[str, dict[str, str]] = {
    "enrollment": {"tags": "statuses", "within_regular_semesters": "within_regular_semesters"},
    "grade_level": {"values": "values", "basis": "basis"},
    "completed_semesters": {"min": "min", "max": "max"},
    "department": {"names": "include", "tags": "fields"},
    "gpa": {"min": "min", "term": "term", "year": "year", "semester": "semester"},
    "percentile_score": {"min": "min", "term": "term", "year": "year", "semester": "semester"},
    "credits": {"min": "min", "basis": "scope", "term": "term", "year": "year",
                "semester": "semester"},
    "income": {"basis": "basis", "max": "max"},
    "special_status": {"tags": "any_of"},
    "residence": {"names": "regions", "basis": "basis", "min_years": "min_years"},
    "age": {"min": "min", "max": "max"},
    "university": {"tags": "types", "names": "regions"},
}
# 평평한 출력에는 없고 변환기가 채우는 값
CONDITION_DEFAULTS: dict[str, dict] = {"gpa": {"scale": 4.5}}
# `overrides`에 쓸 수 있는 키 (원 스키마의 *Overrides 정의)
OVERRIDE_KEYS: dict[str, tuple[str, ...]] = {
    "grade_level": ("values",),
    "completed_semesters": ("min", "max"),
    "gpa": ("min",), "percentile_score": ("min",), "credits": ("min",),
    "income": ("max",),
    "age": ("min", "max"),
}
CONDITION_TYPES = tuple(CONDITION_FIELDS)
GROUP_TYPE = "any_of"
# 평평한 조건(`FlatMember`)이 가질 수 있는 값 필드 전체
MEMBER_VALUE_FIELDS = tuple(dict.fromkeys(f for m in CONDITION_FIELDS.values() for f in m))

RULE_FIELDS: dict[str, tuple[str, ...]] = {
    "allowed": (), "tuition_cap_difference": (), "no_double_support": (),
    "exclude_if_other_coverage": ("min_ratio",),
    "exclude_if_received": ("names",),
    "living_cap": ("max_krw",),
    "other": ("text",),
}
RULE_VALUE_FIELDS = tuple(dict.fromkeys(f for fs in RULE_FIELDS.values() for f in fs))

_OVERRIDE_PREFIX = "overrides_"
_EVIDENCE_FIELDS = ("quote", "source_field")


def _filled(v) -> bool:
    return v is not None and v != [] and v != {} and v != ""


class _Reject(Exception):
    """이 항목은 원 스키마로 바꿀 수 없다 → unparsed (이유 문자열)."""


# --- 평평한 → 원 -------------------------------------------------------------------------

def _evidence(flat: dict) -> dict | None:
    quote = flat.get("quote")
    if not isinstance(quote, str) or not quote:
        return None
    ev = {"quote": quote}
    if _filled(flat.get("source_field")):
        ev["source_field"] = flat["source_field"]
    return ev


def _region(name) -> dict:
    if not isinstance(name, str):
        raise _Reject("regions 항목이 문자열이 아님")
    parts = name.split(None, 1)
    if not parts:
        raise _Reject("빈 지역")
    return {"sido": parts[0], **({"sigungu": parts[1]} if len(parts) > 1 else {})}


def _convert_value(ctype: str, orig_field: str, value):
    if ctype == "residence" and orig_field == "regions":
        return [_region(n) for n in value] if isinstance(value, list) else value
    return value


def _flat_member_to_condition(flat: dict, *, allow_group: bool) -> dict:
    ctype = flat.get("type")
    if ctype == GROUP_TYPE:
        if not allow_group:
            raise _Reject("OR 묶음 안에 또 OR 묶음")
        return _flat_group_to_condition(flat)
    if ctype not in CONDITION_FIELDS:
        raise _Reject(f"알 수 없는 조건 타입: {ctype!r}")
    fields = CONDITION_FIELDS[ctype]
    stray = [k for k in (*MEMBER_VALUE_FIELDS, "groups")
             if k not in fields and _filled(flat.get(k))]
    allowed_ov = OVERRIDE_KEYS.get(ctype, ())
    out: dict = {"type": ctype}
    for fk, ok in fields.items():
        if _filled(flat.get(fk)):
            out[ok] = _convert_value(ctype, ok, flat[fk])
    overrides: dict = {}
    for kind in ("final_year", "five_year"):
        ov = flat.get(_OVERRIDE_PREFIX + kind)
        if not _filled(ov):
            continue
        if not isinstance(ov, dict):
            raise _Reject(f"{_OVERRIDE_PREFIX}{kind}가 객체가 아님")
        given = {k: v for k, v in ov.items() if _filled(v)}
        bad = [k for k in given if k not in allowed_ov]
        if bad:
            stray.append(f"{_OVERRIDE_PREFIX}{kind}.{'/'.join(bad)}")
        if given:
            overrides[kind] = given
    if stray:
        raise _Reject(f"{ctype} 조건에 쓸 수 없는 필드가 채워짐: {', '.join(stray)}")
    if overrides:
        out["overrides"] = overrides
    out.update(CONDITION_DEFAULTS.get(ctype, {}))
    out["evidence"] = _evidence(flat) or {"quote": ""}
    return out


def _flat_group_to_condition(flat: dict) -> dict:
    stray = [k for k in (*MEMBER_VALUE_FIELDS, "overrides_final_year", "overrides_five_year")
             if _filled(flat.get(k))]
    if stray:
        raise _Reject(f"any_of 묶음에 쓸 수 없는 필드가 채워짐: {', '.join(stray)}")
    groups = flat.get("groups")
    if not isinstance(groups, list) or not all(isinstance(g, list) for g in groups):
        raise _Reject("groups가 그룹 목록이 아님")
    out_groups = []
    for g in groups:
        out_groups.append([_flat_member_to_condition(m, allow_group=False) if isinstance(m, dict)
                           else _raise("그룹 원소가 객체가 아님") for m in g])
    return {"any_of": out_groups, "evidence": _evidence(flat) or {"quote": ""}}


def _raise(msg: str):
    raise _Reject(msg)


def _flat_rule_to_rule(flat: dict) -> dict:
    rtype = flat.get("type")
    if rtype not in RULE_FIELDS:
        raise _Reject(f"알 수 없는 중복 규칙 타입: {rtype!r}")
    allowed = RULE_FIELDS[rtype]
    stray = [k for k in RULE_VALUE_FIELDS if k not in allowed and _filled(flat.get(k))]
    if stray:
        raise _Reject(f"{rtype} 규칙에 쓸 수 없는 필드가 채워짐: {', '.join(stray)}")
    missing = [k for k in allowed if not _filled(flat.get(k))]
    if missing:
        raise _Reject(f"{rtype} 규칙에 필요한 필드가 없음: {', '.join(missing)}")
    out = {"type": rtype, **{k: flat[k] for k in allowed}}
    out["evidence"] = _evidence(flat) or {"quote": ""}
    return out


def _describe(item, why: str, label: str) -> dict:
    body = (json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list))
            else json.dumps(str(item), ensure_ascii=False))
    return {"text": f"{label} (평평한 출력 변환 실패: {why}, 확인 필요): {body}", "evidence": None}


def _items(value) -> list:
    return value if isinstance(value, list) else []


def flat_to_record(flat: dict, source: dict | None = None) -> dict:
    """평평한 LLM 출력 → 원 스키마 v1 레코드 (검증 전). 바꿀 수 없는 조건·규칙은 `unparsed`로 보낸다.

    `source`는 후처리가 공고 정보로 다시 덮어쓰므로 없으면 생략한다."""
    rec: dict = {"schema_version": "1"}
    if source is not None:
        rec["source"] = source
    unparsed: list[dict] = []

    for key in ("notice_type", "name", "organization", "category", "apply_route", "track_selection",
                "selection_note"):
        if key in flat and _filled(flat[key]):  # 빈 문자열은 키를 뺀다 (선택 필드 minLength 위반 방지)
            rec[key] = flat[key]
    if flat.get("target_year") is not None and flat.get("target_semester") is not None:
        rec["target_term"] = {"year": flat["target_year"], "semester": flat["target_semester"]}
    if isinstance(flat.get("documents"), list):
        rec["documents"] = flat["documents"]

    def with_evidence(item: dict, extra: tuple[str, ...]) -> dict:
        out = {k: item[k] for k in extra if k in item and item[k] is not None}
        out["evidence"] = _evidence(item) or {"quote": ""}
        return out

    if "schedule" in flat:
        steps = []
        for s in _items(flat["schedule"]):
            if not isinstance(s, dict):
                continue
            blanked = [k for k in ("start", "end") if k in s and not _filled(s[k])]
            if len(blanked) == sum(k in s for k in ("start", "end")) and blanked:
                continue  # 날짜 칸이 모두 빈 값뿐인 단계는 버린다
            steps.append(with_evidence({k: v for k, v in s.items() if k not in blanked},
                                       ("step", "start", "end", "is_deadline")))
        rec["schedule"] = steps
    if "tracks" in flat:
        tracks = []
        for t in _items(flat["tracks"]):
            if not isinstance(t, dict):
                continue
            amount = {"kind": t.get("amount_kind")}
            if t.get("amount_value") is not None:
                amount["value"] = t["amount_value"]
            rules = []
            for r in _items(t.get("duplicate_rules")):
                try:
                    rules.append(_flat_rule_to_rule(r))
                except _Reject as e:
                    unparsed.append(_describe(r, str(e), "중복규칙"))
            track = with_evidence(t, ("name", "nature"))
            track["amount"] = amount
            track["duplicate_rules"] = rules
            tracks.append(track)
        rec["tracks"] = tracks
    if "conditions" in flat:
        conds = []
        for c in _items(flat["conditions"]):
            try:
                if not isinstance(c, dict):
                    raise _Reject("조건이 객체가 아님")
                conds.append(_flat_member_to_condition(c, allow_group=True))
            except _Reject as e:
                unparsed.append(_describe(c, str(e), "조건"))
        rec["conditions"] = conds
    if "self_checks" in flat:
        rec["self_checks"] = [with_evidence(s, ("text",))
                              for s in _items(flat["self_checks"]) if isinstance(s, dict)]
    if "unparsed" in flat:
        for u in _items(flat["unparsed"]):
            if isinstance(u, dict):
                unparsed.append({"text": u.get("text"), "evidence": _evidence(u)})
        rec["unparsed"] = unparsed
    elif unparsed:
        rec["unparsed"] = unparsed
    # 변환 실패 항목은 unparsed 뒤쪽에 붙는다 (모델이 낸 unparsed가 앞)
    return rec


# --- 원 → 평평한 (mock·테스트용 역변환) ---------------------------------------------------

def _flat_evidence(item: dict, into: dict) -> dict:
    ev = item.get("evidence")
    if isinstance(ev, dict):
        into["quote"] = ev["quote"]
        if "source_field" in ev:
            into["source_field"] = ev["source_field"]
    return into


def _condition_to_flat(c: dict) -> dict:
    if "any_of" in c and "type" not in c:
        out = {"type": GROUP_TYPE,
               "groups": [[_condition_to_flat(m) for m in g] for g in c["any_of"]]}
        return _flat_evidence(c, out)
    ctype = c["type"]
    out = {"type": ctype}
    for fk, ok in CONDITION_FIELDS[ctype].items():
        if ok in c:
            v = c[ok]
            if ctype == "residence" and ok == "regions":
                v = [r["sido"] + (f" {r['sigungu']}" if "sigungu" in r else "") for r in v]
            out[fk] = v
    for kind, ov in c.get("overrides", {}).items():
        out[_OVERRIDE_PREFIX + kind] = dict(ov)
    return _flat_evidence(c, out)


def record_to_flat(rec: dict) -> dict:
    """원 스키마 레코드 → 평평한 출력 (`flat_to_record`의 역). `source`·`schema_version`은 뺀다.

    mock과 왕복 테스트가 쓴다. 원 스키마를 만족하지 않는 레코드(일부러 틀린 mock 시나리오)도 최대한 바꾼다."""
    out: dict = {}
    for key in ("notice_type", "name", "organization", "category", "apply_route", "track_selection",
                "selection_note", "documents"):
        if key in rec:
            out[key] = rec[key]
    if "target_term" in rec:
        out["target_year"] = rec["target_term"]["year"]
        out["target_semester"] = rec["target_term"]["semester"]
    if "schedule" in rec:
        out["schedule"] = [_flat_evidence(s, {k: s[k] for k in ("step", "start", "end", "is_deadline")
                                              if k in s}) for s in rec["schedule"]]
    if "tracks" in rec:
        tracks = []
        for t in rec["tracks"]:
            ft = {k: t[k] for k in ("name", "nature") if k in t}
            ft["amount_kind"] = t["amount"]["kind"]
            if "value" in t["amount"]:
                ft["amount_value"] = t["amount"]["value"]
            ft["duplicate_rules"] = [
                _flat_evidence(r, {"type": r["type"], **{k: r[k] for k in RULE_FIELDS[r["type"]]}})
                for r in t["duplicate_rules"]]
            tracks.append(_flat_evidence(t, ft))
        out["tracks"] = tracks
    if "conditions" in rec:
        out["conditions"] = [_condition_to_flat(c) for c in rec["conditions"]]
    if "self_checks" in rec:
        out["self_checks"] = [_flat_evidence(s, {"text": s["text"]}) for s in rec["self_checks"]]
    if "unparsed" in rec:
        out["unparsed"] = [_flat_evidence(u, {"text": u["text"]}) for u in rec["unparsed"]]
    return out
