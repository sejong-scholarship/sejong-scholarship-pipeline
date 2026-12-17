"""JSON Schema 검증 함수와 CLI.

사용법:
    uv run python -m sejong_pipeline.schema.validate --kind eligibility examples/records
    # 정답셋: 폴더 안 *.json(라벨)만 검사하고 같은 이름 .txt(원문)는 라벨로 보지 않는다.
    # --check-quotes는 근거 quote가 옆 .txt 원문(공백 정규화 후)에 있는지까지 본다.
    uv run python -m sejong_pipeline.schema.validate --kind eligibility --check-quotes eval/goldset
"""

import argparse
import json
import pathlib
import re
import sys
from functools import cache

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

SCHEMA_DIR = pathlib.Path(__file__).resolve().parents[3] / "schema"
KINDS = ("eligibility", "profile", "judgment-fixture")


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


def quote_errors(doc: dict, source_path: pathlib.Path) -> list[str]:
    """근거 quote가 원문 `.txt`(공백 정규화 후)의 부분 문자열인지 검사한다."""
    if not source_path.exists():
        return [f"$: 원문 파일 없음 ({source_path.name})"]
    source = normalize_ws(source_path.read_text(encoding="utf-8"))
    return [f"{p}: 원문에 없는 quote: {q!r}" for p, q in collect_quotes(doc)
            if normalize_ws(q) not in source]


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
    args = parser.parse_args(argv)

    failed = 0
    checked = 0
    for path in _iter_files(args.paths):
        checked += 1
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            errors = [f"$: 파일을 읽을 수 없음 ({e})"]
        else:
            errors = validate(args.kind, doc)
            if args.kind == "eligibility" and isinstance(doc, dict):
                errors += department_errors(doc)
                if args.check_quotes:
                    errors += quote_errors(doc, path.with_suffix(".txt"))
        if errors:
            failed += 1
            print(f"{path}:")
            for err in errors:
                print(f"  {err}")
    print(f"{checked}개 파일 검사, {failed}개 실패", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
