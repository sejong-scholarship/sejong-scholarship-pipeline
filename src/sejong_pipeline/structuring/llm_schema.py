"""LLM 출력용 **평평한** 스키마를 원 스키마에서 생성한다 (ADR-005, `tech/structuring.md` §3).

구조화 출력(`output_config.format`)은 문법을 컴파일하므로 `anyOf`·선택 속성이 많으면
`400 The compiled grammar is too large`로 거부된다. 그래서 원 스키마(`schema/eligibility.v1.schema.json`)의
`oneOf` 조건 12종·중복 규칙 7종 등을 **하나의 객체**로 펴고(`flat.py`의 필드 표), 받은 뒤
`flat.flat_to_record`로 원 스키마 레코드로 되돌려 기존 검증(`parse_record`)을 거친다.

enum·필드 목록은 원 스키마에서 읽어 만든다 (손으로 고치지 않는다). 모양이 어긋나면 생성이 실패한다.
`uv run python scripts/gen_llm_schema.py`로 다시 만들고, CI가 최신 여부를 검사한다.

- `anyOf`·`oneOf`·`$ref` 재귀·`if`/`then` 없음. 숫자 범위·길이·`format`도 쓰지 않는다 (받은 뒤 검증이 잡는다)
- 모든 객체 `additionalProperties: false`
- 근거는 `quote`·`source_field` 평평 필드, 조건 값 필드는 타입이 공유 (`flat.py` docstring)
- OR 묶음은 `type: "any_of"` + `groups`(`FlatMember`의 목록의 목록) — 재귀를 피하려고 멤버는 `groups`가 없는 별도 정의
"""

from __future__ import annotations

import json
import pathlib

from sejong_pipeline.structuring.flat import (
    CONDITION_DEFAULTS,
    CONDITION_FIELDS,
    CONDITION_TYPES,
    GROUP_TYPE,
    OVERRIDE_KEYS,
    RULE_FIELDS,
)

SCHEMA_DIR = pathlib.Path(__file__).resolve().parents[3] / "schema"
LLM_SCHEMA_PATH = SCHEMA_DIR / "eligibility.v1.llm.schema.json"


def _ref(name: str) -> dict:
    return {"$ref": f"#/$defs/{name}"}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


def _arr(items: dict, description: str | None = None) -> dict:
    out = {"type": "array", "items": items}
    if description:
        out["description"] = description
    return out


def _union_enum(*enums: list) -> list:
    """enum 목록들을 순서를 지켜 합친다 (중복 제거)."""
    return list(dict.fromkeys(v for e in enums for v in e))


def _unique_union(*enums: list) -> list:
    merged = [v for e in enums for v in e]
    if len(set(merged)) != len(merged):
        raise ValueError(f"합친 enum에 겹치는 값이 있다 — 평평한 필드로 합칠 수 없다: {merged}")
    return merged


def _cond_def(original: dict, name: str) -> dict:
    return original["$defs"][name]


def _condition_defs(original: dict) -> dict[str, dict]:
    """조건 타입 → 원 스키마 정의 (`Condition.oneOf` 순서)."""
    out = {}
    for ref in original["$defs"]["Condition"]["oneOf"]:
        d = _cond_def(original, ref["$ref"].rsplit("/", 1)[-1])
        out[d["properties"]["type"]["const"]] = d
    return out


def _check_tables(original: dict) -> None:
    """`flat.py`의 필드 표가 원 스키마와 어긋나지 않는지 확인한다."""
    defs = _condition_defs(original)
    if tuple(defs) != CONDITION_TYPES:
        raise ValueError(f"조건 타입이 다르다: 원={tuple(defs)} 표={CONDITION_TYPES}")
    for ctype, d in defs.items():
        props = set(d["properties"]) - {"type", "evidence", "overrides"}
        props -= set(CONDITION_DEFAULTS.get(ctype, {}))
        if props != set(CONDITION_FIELDS[ctype].values()):
            raise ValueError(f"{ctype} 필드가 다르다: 원={sorted(props)} 표={CONDITION_FIELDS[ctype]}")
        if ("overrides" in d["properties"]) != (ctype in OVERRIDE_KEYS):
            raise ValueError(f"{ctype} overrides 유무가 다르다")
    rules = {}
    for ref in original["$defs"]["DuplicateRule"]["oneOf"]:
        d = _cond_def(original, ref["$ref"].rsplit("/", 1)[-1])
        rules[d["properties"]["type"]["const"]] = sorted(set(d["properties"]) - {"type", "evidence"})
    if rules != {k: sorted(v) for k, v in RULE_FIELDS.items()}:
        raise ValueError(f"중복 규칙 필드가 다르다: 원={rules} 표={RULE_FIELDS}")


def build_llm_schema(original: dict) -> dict:
    """원 스키마(dict)에서 평평한 LLM 출력용 스키마를 만든다 (입력은 바꾸지 않는다)."""
    _check_tables(original)
    d = original["$defs"]
    root = original["properties"]
    cdefs = _condition_defs(original)

    def prop(ctype: str, name: str) -> dict:
        return cdefs[ctype]["properties"][name]

    tags = _unique_union(prop("enrollment", "statuses")["items"]["enum"],
                         prop("special_status", "any_of")["items"]["enum"],
                         prop("department", "fields")["items"]["enum"],
                         prop("university", "types")["items"]["enum"])
    basis = _union_enum(prop("grade_level", "basis")["enum"], prop("income", "basis")["enum"],
                        prop("residence", "basis")["enum"], prop("credits", "scope")["enum"])
    quote = {"type": "string", "description": "원문에서 한 글자도 바꾸지 않고 복사한 근거 문장"}
    source_field = {"type": "string", "description": "근거가 나온 컬럼명(한국장학재단) · body · 첨부파일 이름"}
    evidence = {"quote": quote, "source_field": source_field}

    override = _obj({"min": {"type": "number"}, "max": {"type": "number"},
                     "values": _arr({"type": "integer"})}, [])
    override["description"] = ("예외 = 기준값 덮어쓰기. 그 조건 타입의 기준값 필드만 쓴다 "
                               "(학점·평점·점수 min / 학년 values / 소득 max / 학기·나이 min·max)")

    member_props = {
        "type": {"type": "string", "enum": list(CONDITION_TYPES)},
        "values": _arr({"type": "integer"}, "grade_level: 학년 목록"),
        "min": {"type": "number", "description": "gpa·percentile_score·credits·completed_semesters·age"},
        "max": {"type": "number", "description": "income·completed_semesters·age"},
        "term": {"type": "string", "enum": d["TermBasis"]["enum"],
                 "description": "gpa·percentile_score·credits의 기준 학기"},
        "year": {"type": "integer", "description": "term = specific일 때만"},
        "semester": {"type": "integer", "enum": d["Term"]["properties"]["semester"]["enum"],
                     "description": "term = specific일 때만"},
        "basis": {"type": "string", "enum": basis,
                  "description": "grade_level: current·next_term / income: kosaf_bracket·"
                                 "median_income_pct / residence: student·guardian·high_school / "
                                 "credits: all·graded_only"},
        "tags": _arr({"type": "string", "enum": tags},
                     "enrollment: 재학 상태 / special_status: 특수 자격 / department: 계열 / "
                     "university: 대학 유형"),
        "within_regular_semesters": {"type": "boolean", "description": "enrollment만"},
        "names": _arr({"type": "string"},
                      "department: 학과 코드 / university: 시도 / residence: \"시도\" 또는 \"시도 시군구\""),
        "min_years": {"type": "number", "description": "residence만"},
        "overrides_final_year": _ref("FlatOverride"),
        "overrides_five_year": _ref("FlatOverride"),
        **evidence,
    }
    group_props = {**member_props,
                   "type": {"type": "string", "enum": [*CONDITION_TYPES, GROUP_TYPE]},
                   "groups": _arr(_arr(_ref("FlatMember")),
                                  "type = any_of만: OR 그룹 목록 (그룹 안은 AND)")}

    rule_props = {
        "type": {"type": "string", "enum": list(RULE_FIELDS)},
        "min_ratio": {"type": "number", "description": "exclude_if_other_coverage: 0~1 (1 = 전액)"},
        "names": _arr({"type": "string"}, "exclude_if_received: 장학금 이름"),
        "max_krw": {"type": "integer", "description": "living_cap"},
        "text": {"type": "string", "description": "other"},
        **evidence,
    }
    amount_kind = d["Amount"]["properties"]["kind"]["enum"]
    track_props = {
        "name": {"type": "string"},
        "amount_kind": {"type": "string", "enum": amount_kind},
        "amount_value": {"type": "number",
                         "description": "fixed_krw: 원 / tuition_ratio: 0~1"},
        "nature": d["Track"]["properties"]["nature"],
        "duplicate_rules": _arr(_ref("FlatDuplicateRule")),
        **evidence,
    }
    schedule_props = {
        "step": {"type": "string"},
        "start": {"type": "string", "description": "YYYY-MM-DD"},
        "end": {"type": "string", "description": "YYYY-MM-DD 또는 YYYY-MM-DDTHH:MM:SS+09:00"},
        "is_deadline": {"type": "boolean"},
        **evidence,
    }
    schema = {
        "description": "장학 공고 자격요건 — 평평한 LLM 출력 (원 스키마 v1로 변환해 검증한다)",
        "type": "object",
        "properties": {
            "notice_type": root["notice_type"],
            "name": {"type": "string"},
            "organization": {"type": "string"},
            "category": root["category"],
            "apply_route": root["apply_route"],
            "target_year": {"type": "integer"},
            "target_semester": {"type": "integer",
                                "enum": d["Term"]["properties"]["semester"]["enum"]},
            "schedule": _arr(_ref("FlatSchedule")),
            "track_selection": root["track_selection"],
            "tracks": _arr(_ref("FlatTrack")),
            "conditions": _arr(_ref("FlatCondition")),
            "self_checks": _arr(_ref("FlatSelfCheck")),
            "unparsed": _arr(_ref("FlatUnparsed")),
            "documents": _arr({"type": "string"}),
            "selection_note": {"type": "string"},
        },
        "required": ["notice_type", "name"],
        "additionalProperties": False,
        "$defs": {
            "FlatSchedule": _obj(schedule_props, ["step", "is_deadline", "quote"]),
            "FlatTrack": _obj(track_props, ["amount_kind", "nature", "duplicate_rules", "quote"]),
            "FlatDuplicateRule": _obj(rule_props, ["type", "quote"]),
            "FlatOverride": override,
            "FlatMember": _obj(member_props, ["type", "quote"]),
            "FlatCondition": _obj(group_props, ["type", "quote"]),
            "FlatSelfCheck": _obj({"text": {"type": "string"}, **evidence}, ["text", "quote"]),
            "FlatUnparsed": _obj({"text": {"type": "string"}, **evidence}, ["text"]),
        },
    }
    schema["$defs"]["FlatMember"]["description"] = (
        "OR 묶음 안의 조건 (any_of 불가). 값 필드는 type에 해당하는 것만 채운다")
    schema["$defs"]["FlatCondition"]["description"] = (
        "조건 하나 (전부 AND). 값 필드는 type에 해당하는 것만 채운다. OR 묶음은 type = any_of + groups")
    schema["$defs"]["FlatUnparsed"]["properties"]["quote"] = {
        **quote, "description": quote["description"] + " (찾지 못하면 생략)"}
    return schema


def schema_metrics(schema: dict) -> dict[str, int]:
    """문법 크기 지표: 전체·선택 속성 수, enum 값 수, anyOf 수, JSON 바이트(`dump_llm_schema` 기준)."""
    m = {"properties": 0, "optional": 0, "enum_values": 0, "anyOf": 0}

    def walk(node):
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                req = set(node.get("required", []))
                m["properties"] += len(props)
                m["optional"] += sum(1 for k in props if k not in req)
            m["enum_values"] += len(node.get("enum", []))
            m["anyOf"] += "anyOf" in node
            for k, v in node.items():
                if k in ("properties", "$defs") and isinstance(v, dict):
                    for sub in v.values():
                        walk(sub)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    m["bytes"] = len(dump_llm_schema(schema).encode("utf-8"))
    return m


def dump_llm_schema(schema: dict) -> str:
    return json.dumps(schema, ensure_ascii=False, indent=2) + "\n"


def load_llm_schema() -> dict:
    return json.loads(LLM_SCHEMA_PATH.read_text(encoding="utf-8"))
