"""세종대 학과 코드 목록(`data/departments.json`) 조회와 레코드 학과 코드 검사."""

import json
import pathlib
import re
from dataclasses import dataclass
from functools import cache

DATA_PATH = pathlib.Path(__file__).resolve().parents[3] / "data/departments.json"


@dataclass(frozen=True)
class Department:
    code: str
    name: str
    college: str
    field: str | None
    program_years: int  # 수업연한 (4 또는 5). 5면 조건의 overrides.five_year 적용
    aliases: tuple[str, ...]


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name)


@cache
def load_departments() -> dict[str, Department]:
    """code → Department. 코드 중복이나 이름·별칭 충돌이 있으면 ValueError."""
    raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    deps: dict[str, Department] = {}
    for item in raw:
        dep = Department(item["code"], item["name"], item["college"], item["field"],
                         item["program_years"], tuple(item["aliases"]))
        if dep.code in deps:
            raise ValueError(f"학과 코드 중복: {dep.code}")
        deps[dep.code] = dep
    _name_index(deps)
    return deps


def _name_index(deps: dict[str, Department]) -> dict[str, Department]:
    index: dict[str, Department] = {}
    for dep in deps.values():
        for name in {_norm(n) for n in (dep.name, *dep.aliases)}:
            if name in index:
                raise ValueError(f"학과 이름·별칭 충돌: {name} ({index[name].code}, {dep.code})")
            index[name] = dep
    return index


@cache
def _index() -> dict[str, Department]:
    return _name_index(load_departments())


def find_department(name: str) -> Department | None:
    """학과명 또는 별칭으로 찾는다 (공백 제거 후 정확히 비교)."""
    return _index().get(_norm(name))


def _iter_conditions(record: dict):
    for cond in record.get("conditions", []):
        if "type" not in cond and "any_of" in cond:
            for group in cond["any_of"]:
                yield from group
        else:
            yield cond


def unknown_department_codes(record: dict) -> list[str]:
    """레코드의 모든 `department.include`(any_of 안 포함) 중 목록에 없는 코드."""
    known = load_departments()
    unknown: list[str] = []
    for cond in _iter_conditions(record):
        if cond.get("type") == "department":
            unknown += [c for c in cond.get("include", []) if c not in known]
    return unknown
