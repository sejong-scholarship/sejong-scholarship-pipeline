"""JSON Schema 검증 함수와 CLI.

사용법:
    uv run python -m sejong_pipeline.schema.validate --kind eligibility examples/records
"""

import argparse
import json
import pathlib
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
        if errors:
            failed += 1
            print(f"{path}:")
            for err in errors:
                print(f"  {err}")
    print(f"{checked}개 파일 검사, {failed}개 실패", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
