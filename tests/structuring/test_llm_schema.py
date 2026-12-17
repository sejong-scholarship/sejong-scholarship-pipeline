"""LLM 출력용 단순화 스키마: 원 스키마에서 생성되고, 원 스키마로 유효한 예시는 LLM 스키마로도 유효."""

import json
import pathlib

import pytest
from jsonschema import Draft202012Validator

from sejong_pipeline.schema.validate import load_schema
from sejong_pipeline.structuring.llm_schema import (
    LLM_SCHEMA_PATH,
    REMOVED_KEYWORDS,
    build_llm_schema,
    dump_llm_schema,
)

ROOT = pathlib.Path(__file__).parents[2]
EXAMPLES = sorted((ROOT / "examples/records").glob("*.json"))


def _walk(node, in_properties=False):
    """스키마 키워드 노드만 돈다 (properties의 속성 이름은 키워드가 아니다)."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield k, v, in_properties
            yield from _walk(v, in_properties=(k in ("properties", "$defs") and not in_properties))
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_three_examples_exist():
    assert len(EXAMPLES) == 3


def test_committed_file_is_up_to_date():
    assert LLM_SCHEMA_PATH.read_text(encoding="utf-8") == dump_llm_schema(
        build_llm_schema(load_schema("eligibility")))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_examples_valid_for_both_schemas(path):
    doc = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator(load_schema("eligibility")).validate(doc)
    Draft202012Validator(build_llm_schema(load_schema("eligibility"))).validate(doc)


def test_no_unsupported_keywords():
    schema = build_llm_schema(load_schema("eligibility"))
    found = {k for k, _, in_props in _walk(schema) if k in REMOVED_KEYWORDS and not in_props}
    assert found == set()


def test_every_object_forbids_additional_properties():
    schema = build_llm_schema(load_schema("eligibility"))

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for v in node.values():
                yield from objects(v)
        elif isinstance(node, list):
            for v in node:
                yield from objects(v)

    objs = list(objects(schema))
    assert len(objs) > 20
    assert all(o.get("additionalProperties") is False for o in objs)


def test_oneof_became_anyof_and_no_recursion():
    schema = build_llm_schema(load_schema("eligibility"))
    assert schema["$defs"]["Condition"].keys() == {"anyOf"}
    assert schema["$defs"]["DuplicateRule"].keys() == {"anyOf"}
    # AnyOf 그룹 안은 Condition만 — AnyOf가 자기 자신으로 돌아오지 않는다
    assert "AnyOf" not in json.dumps(schema["$defs"]["AnyOf"])


def test_schema_unchanged_semantics_for_required_and_enums():
    schema = build_llm_schema(load_schema("eligibility"))
    original = load_schema("eligibility")
    assert schema["required"] == original["required"]
    assert schema["$defs"]["Track"]["required"] == original["$defs"]["Track"]["required"]
    assert (schema["$defs"]["SpecialStatusCondition"]["properties"]["any_of"]["items"]["enum"]
            == original["$defs"]["SpecialStatusCondition"]["properties"]["any_of"]["items"]["enum"])
