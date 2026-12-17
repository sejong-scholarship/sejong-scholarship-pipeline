"""JSON Schema 검증 함수와 CLI.

사용법:
    uv run python -m sejong_pipeline.schema.validate --kind eligibility examples/records
    # 정답셋: 폴더 안 *.json(라벨)만 검사하고 같은 이름 .txt(원문)는 라벨로 보지 않는다.
    # --check-quotes는 근거 quote가 옆 .txt 원문(공백 정규화 후)에 있는지까지 본다.
    uv run python -m sejong_pipeline.schema.validate --kind eligibility --check-quotes eval/goldset
    # 라벨링 도구 라벨(채점 5필드). 원문이 다른 폴더면 --source-dir, 미완료 라벨까지 막으려면 --require-complete
    uv run python -m sejong_pipeline.schema.validate --kind goldset-label --check-quotes \\
        --source-dir eval/goldset eval/goldset-pilot/<이름>
"""

import argparse
import json
import pathlib
import re
import sys
from functools import cache

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from sejong_pipeline.schema import goldset_label

SCHEMA_DIR = pathlib.Path(__file__).resolve().parents[3] / "schema"
KINDS = ("eligibility", "profile", "judgment-fixture", "goldset-label")


def load_schema(name: str) -> dict:
    """`schema/{name}.v1.schema.json`을 읽는다."""
    if name not in KINDS:
        raise ValueError(f"알 수 없는 스키마: {name} (가능: {', '.join(KINDS)})")
    return json.loads((SCHEMA_DIR / f"{name}.v1.schema.json").read_text(encoding="utf-8"))


@cache
def _registry() -> Registry:
    """스키마 사이 `$ref`(예: 판정 케이스 → 프로필)를 풀기 위한 레지스트리."""
    resources = []
    for path in sorted(SCHEMA_DIR.glob("*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        if "$id" not in schema:  # LLM 출력용 단순화 스키마(*.llm.schema.json)는 $ref 대상이 아니다
            continue
        resources.append((schema["$id"], Resource.from_contents(schema)))
    return Registry().with_resources(resources)


@cache
def _validator(kind: str) -> Draft202012Validator:
    return Draft202012Validator(load_schema(kind), registry=_registry(),
                                format_checker=FormatChecker())


def validate(kind: str, doc: dict) -> list[str]:
    """오류가 없으면 `[]`, 있으면 `"<JSON 경로>: <메시지>"` 목록."""
    errors = sorted(_validator(kind).iter_errors(doc), key=lambda e: list(map(str, e.path)))
    return [f"{e.json_path}: {e.message}" for e in errors]


ELIGIBILITY_ID = ("https://github.com/sejong-scholarship/sejong-scholarship-pipeline/schema/"
                  "eligibility.v1.schema.json")


def condition_errors(cond: dict, path: str) -> list[str]:
    """조건 하나(또는 any_of 묶음)를 해당 타입 정의로만 검증한다.

    `conditions` 항목은 anyOf/oneOf라 전체 검증 오류가 "어느 스키마에도 맞지 않음"뿐이다. 이 함수는
    타입별 정의(`GpaCondition` 등)로 검증해 어떤 필드가 문제인지 알려 준다 (라벨링 도구 화면용)."""
    if not isinstance(cond, dict):
        return [f"{path}: 객체여야 한다"]
    if "type" not in cond and "any_of" in cond:
        # 묶음 안 조건 오류는 아래에서 타입별로 다시 구하므로 "어느 스키마에도 안 맞음"은 버린다
        errors = [e for e in _def_errors("AnyOf", cond, path) if ".any_of[" not in e.partition(": ")[0]]
        groups = cond.get("any_of")
        if isinstance(groups, list):
            for gi, group in enumerate(groups):
                for ci, member in enumerate(group if isinstance(group, list) else []):
                    errors += condition_errors(member, f"{path}.any_of[{gi}][{ci}]")
        return errors
    name = "".join(w.capitalize() for w in str(cond.get("type", "")).split("_")) + "Condition"
    if name not in load_schema("eligibility")["$defs"]:
        return [f"{path}.type: 알 수 없는 조건 타입: {cond.get('type')!r}"]
    return _def_errors(name, cond, path)


def _def_errors(name: str, doc: dict, path: str) -> list[str]:
    v = Draft202012Validator({"$ref": f"{ELIGIBILITY_ID}#/$defs/{name}"}, registry=_registry(),
                             format_checker=FormatChecker())
    return [f"{path}{e.json_path[1:]}: {e.message}"
            for e in sorted(v.iter_errors(doc), key=lambda e: list(map(str, e.path)))]


def parse_record(doc: dict):
    """JSON Schema 검증 후 Pydantic `ScholarshipRecord`로 만든다.

    생성된 Pydantic 모델은 if/then 규칙(신청 공고 필수 필드, term=specific의 year·semester,
    금액 value 등)을 표현하지 못한다. 레코드를 받을 때는 모델을 직접 쓰지 말고 이 함수를 쓴다.
    """
    from sejong_pipeline.schema.models import ScholarshipRecord

    errors = validate("eligibility", doc)
    if errors:
        raise ValueError("자격요건 레코드 검증 실패:\n" + "\n".join(errors))
    return ScholarshipRecord.model_validate(doc)


def normalize_ws(text: str) -> str:
    """공백 문자(줄바꿈·탭 포함) 연속을 공백 하나로 바꾸고 양끝을 자른다."""
    return re.sub(r"\s+", " ", text).strip()


def collect_quotes(doc, path: str = "$") -> list[tuple[str, str]]:
    """문서 안 모든 `evidence.quote`를 `(JSON 경로, quote)`로 모은다 (`evidence: null`은 건너뜀)."""
    found: list[tuple[str, str]] = []
    if isinstance(doc, dict):
        for key, value in doc.items():
            sub = f"{path}.{key}"
            if key == "evidence" and isinstance(value, dict) and isinstance(value.get("quote"), str):
                found.append((f"{sub}.quote", value["quote"]))
            else:
                found += collect_quotes(value, sub)
    elif isinstance(doc, list):
        for i, item in enumerate(doc):
            found += collect_quotes(item, f"{path}[{i}]")
    return found


def empty_quote_errors(doc: dict) -> list[str]:
    """공백 정규화 후 빈 quote는 어떤 원문의 부분 문자열이기도 하므로 거부한다."""
    return [f"{p}: 빈 quote (공백뿐인 근거)" for p, q in collect_quotes(doc) if not normalize_ws(q)]


def quote_errors(doc: dict, source_path: pathlib.Path) -> list[str]:
    """근거 quote가 비어 있지 않고 원문 `.txt`(공백 정규화 후)의 부분 문자열인지 검사한다."""
    empty = empty_quote_errors(doc)
    if not source_path.exists():
        return empty + [f"$: 원문 파일 없음 ({source_path.name})"]
    source = normalize_ws(source_path.read_text(encoding="utf-8"))
    return empty + [f"{p}: 원문에 없는 quote: {q!r}" for p, q in collect_quotes(doc)
                    if normalize_ws(q) and normalize_ws(q) not in source]


def source_path_for(label_path: pathlib.Path, source_dir: pathlib.Path | None) -> pathlib.Path:
    """라벨의 원문 .txt 위치: 같은 폴더의 같은 이름, 없으면 `<source_dir>/<출처 폴더>/<이름>.txt`."""
    own = label_path.with_suffix(".txt")
    if source_dir is None or own.exists():
        return own
    return source_dir / label_path.parent.name / own.name


def department_errors(doc: dict) -> list[str]:
    from sejong_pipeline.schema.departments import unknown_department_codes

    return [f"$.conditions: 학과 목록(data/departments.json)에 없는 department.include 코드: {c}"
            for c in unknown_department_codes(doc)]


def _iter_files(paths: list[str]):
    for p in map(pathlib.Path, paths):
        if p.is_dir():
            yield from sorted(p.rglob("*.json"))
        else:
            yield p


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JSON 파일을 스키마로 검증한다")
    parser.add_argument("--kind", required=True, choices=KINDS)
    parser.add_argument("paths", nargs="+", help="파일 또는 폴더 (폴더면 하위 *.json 전부)")
    parser.add_argument("--check-quotes", action="store_true",
                        help="eligibility: 근거 quote가 같은 이름 .txt 원문에 있는지 검사")
    parser.add_argument("--source-dir", type=pathlib.Path,
                        help="--check-quotes 때 원문 .txt를 찾을 폴더 (예: eval/goldset). "
                             "라벨 옆에 .txt가 없을 때만 쓴다")
    parser.add_argument("--require-complete", action="store_true",
                        help="goldset-label: 미확정 필드가 있는 application 라벨도 실패로 본다")
    args = parser.parse_args(argv)

    failed = 0
    checked = 0
    status_counts = {"complete": 0, "incomplete": 0, "excluded": 0}
    for path in _iter_files(args.paths):
        checked += 1
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            errors = [f"$: 파일을 읽을 수 없음 ({e})"]
        else:
            errors = validate(args.kind, doc)
            if args.kind in ("eligibility", "goldset-label") and isinstance(doc, dict):
                errors += department_errors(doc)
                if args.check_quotes:
                    errors += quote_errors(doc, source_path_for(path, args.source_dir))
                else:
                    errors += empty_quote_errors(doc)
            if args.kind == "goldset-label" and isinstance(doc, dict) and not errors:
                errors += goldset_label.semantic_errors(doc)
                status = goldset_label.label_status(doc)
                status_counts[status] += 1
                if status == "incomplete" and args.require_complete:
                    miss = ", ".join(goldset_label.FIELD_NAMES[k]
                                     for k in goldset_label.missing_fields(doc))
                    errors.append(f"$: 미확정 필드: {miss}")
        if errors:
            failed += 1
            print(f"{path}:")
            for err in errors:
                print(f"  {err}")
    print(f"{checked}개 파일 검사, {failed}개 실패", file=sys.stderr)
    if args.kind == "goldset-label":
        print(f"완료 {status_counts['complete']} · 미완료 {status_counts['incomplete']} · "
              f"제외(application 아님) {status_counts['excluded']}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
