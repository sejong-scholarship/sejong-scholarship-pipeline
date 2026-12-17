"""정답셋 라벨(`goldset-label`) 판정 도구: 완료 여부, none 충돌, 상태.

라벨 형식은 `schema/goldset-label.v1.schema.json`. 채점 필드 5개의 키와 한글 이름은 아래 표.
"""

from __future__ import annotations

# none 키 → (한글 이름, 그 필드를 이루는 조건 타입)
FIELD_NAMES = {"grade": "학년", "department": "학과", "grades": "성적", "income": "소득분위",
               "schedule": "신청기간"}
FIELD_TYPES = {
    "grade": {"grade_level", "completed_semesters"},
    "department": {"department"},
    "grades": {"gpa", "percentile_score", "credits"},
    "income": {"income"},
}

COMPLETE = "complete"
INCOMPLETE = "incomplete"
EXCLUDED = "excluded"


def is_goldset_label(doc: dict) -> bool:
    return isinstance(doc, dict) and "label_version" in doc


def iter_conditions(doc: dict):
    """최상위 조건과 any_of 그룹 안 조건을 모두 낸다 (`special_status`도 `any_of` 키를 쓰므로 `type` 유무로 구분)."""
    for cond in doc.get("conditions") or []:
        if isinstance(cond, dict) and "type" not in cond and "any_of" in cond:
            for group in cond["any_of"]:
                yield from (c for c in group if isinstance(c, dict))
        elif isinstance(cond, dict):
            yield cond


def has_schedule_deadline(doc: dict) -> bool:
    return any(isinstance(s, dict) and s.get("is_deadline") and s.get("end")
               for s in doc.get("schedule") or [])


def field_present(doc: dict, key: str) -> bool:
    """그 필드의 조건(또는 마감 단계)이 라벨에 있는가."""
    if key == "schedule":
        return has_schedule_deadline(doc)
    return any(c.get("type") in FIELD_TYPES[key] for c in iter_conditions(doc))


def field_has_content(doc: dict, key: str) -> bool:
    """none 모순 검사용: 그 필드에 해당하는 내용이 하나라도 있는가.

    일정은 마감 단계가 아니어도 시작일·종료일이 있는 단계가 있으면 내용이 있는 것이다
    (`field_present`는 완료 판정용이라 마감일이 있는 단계만 본다)."""
    if key == "schedule":
        return any(isinstance(s, dict) and (s.get("start") or s.get("end"))
                   for s in doc.get("schedule") or [])
    return field_present(doc, key)


def missing_fields(doc: dict) -> list[str]:
    """조건도 없고 none에도 없어 미확정인 필드 키."""
    none = set(doc.get("none") or [])
    return [k for k in FIELD_NAMES if k not in none and not field_present(doc, k)]


def label_status(doc: dict) -> str:
    """excluded(application 아님) > incomplete(미확정 필드 있음) > complete."""
    if doc.get("notice_type") != "application":
        return EXCLUDED
    return INCOMPLETE if missing_fields(doc) else COMPLETE


def semantic_errors(doc: dict) -> list[str]:
    """스키마로 못 보는 모순: none에 적은 필드에 조건이 있는 경우."""
    if doc.get("notice_type") != "application":
        return []
    errors = []
    for key in doc.get("none") or []:
        if key in FIELD_NAMES and field_has_content(doc, key):
            errors.append(f"$.none: '{key}'({FIELD_NAMES[key]})는 none에 있는데 조건이 있다")
    return errors
