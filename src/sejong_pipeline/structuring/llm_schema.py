"""LLM 출력용 단순화 스키마를 원 스키마에서 생성한다 (ADR-005, `tech/structuring.md` §3).

구조화 출력(`output_config.format`)이 지원하지 않는 기능을 원 스키마
(`schema/eligibility.v1.schema.json`)에서 뺀 것이다. 손으로 고치지 않는다 —
`uv run python scripts/gen_llm_schema.py`로 다시 만들고, CI가 최신 여부를 검사한다.

- `oneOf` → `anyOf`
- `if`/`then`/`else`/`not`/`allOf`(원 스키마에서는 if/then 묶음뿐) 제거
- 숫자 범위(`minimum` `maximum` `exclusiveMinimum` `exclusiveMaximum` `multipleOf`),
  길이·개수(`minLength` `maxLength` `minItems` `maxItems` `uniqueItems` `minProperties`
  `maxProperties`) 제거
- 모든 object에 `additionalProperties: false`
- `$schema` `$id` `title` 제거. 재귀 참조는 원 스키마에도 없다 (검사한다)

빠진 제약은 받은 뒤 원 스키마 검증(`parse_record`)이 다시 잡는다.
"""

from __future__ import annotations

import copy
import json
import pathlib

SCHEMA_DIR = pathlib.Path(__file__).resolve().parents[3] / "schema"
LLM_SCHEMA_PATH = SCHEMA_DIR / "eligibility.v1.llm.schema.json"

CONVERTED_KEYWORDS = ("oneOf",)
REMOVED_KEYWORDS = frozenset({
    "if", "then", "else", "not", "allOf",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "minItems", "maxItems", "uniqueItems",
    "minProperties", "maxProperties",
    "$schema", "$id", "title",
})
# 이 키 아래는 {이름: 스키마} 사전이라 키가 키워드가 아니다
_NAMED_SCHEMAS = ("properties", "$defs")


def _convert(node):
    if isinstance(node, list):
        return [_convert(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key in _NAMED_SCHEMAS and isinstance(value, dict):
            out[key] = {name: _convert(sub) for name, sub in value.items()}
        elif key in REMOVED_KEYWORDS:
            continue
        elif key == "oneOf":
            out["anyOf"] = _convert(value)
        else:
            out[key] = _convert(value)
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
    return out


def _refs(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "$ref":
                yield v
            else:
                yield from _refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _refs(v)


def _assert_no_recursion(schema: dict) -> None:
    defs = schema.get("$defs", {})

    def visit(name: str, stack: tuple[str, ...]):
        if name in stack:
            raise ValueError(f"재귀 참조는 구조화 출력이 지원하지 않는다: {' -> '.join(stack)} -> {name}")
        for ref in _refs(defs[name]):
            visit(ref.rsplit("/", 1)[-1], stack + (name,))

    for ref in _refs({k: v for k, v in schema.items() if k != "$defs"}):
        visit(ref.rsplit("/", 1)[-1], ())


def build_llm_schema(original: dict) -> dict:
    """원 스키마(dict)에서 LLM 출력용 스키마를 만든다 (입력은 바꾸지 않는다)."""
    schema = _convert(copy.deepcopy(original))
    _assert_no_recursion(schema)
    return schema


def dump_llm_schema(schema: dict) -> str:
    return json.dumps(schema, ensure_ascii=False, indent=2) + "\n"


def load_llm_schema() -> dict:
    return json.loads(LLM_SCHEMA_PATH.read_text(encoding="utf-8"))
