"""LLM 출력용 평평한 스키마: 원 스키마에서 생성되고, `anyOf` 없이 문법이 작다."""

import json
import pathlib

import pytest
from jsonschema import Draft202012Validator

from sejong_pipeline.schema.validate import load_schema
from sejong_pipeline.structuring.flat import (
    CONDITION_FIELDS,
    GROUP_TYPE,
    RULE_FIELDS,
    record_to_flat,
)
from sejong_pipeline.structuring.llm_schema import (
    LLM_SCHEMA_PATH,
    build_llm_schema,
    dump_llm_schema,
    schema_metrics,
)

ROOT = pathlib.Path(__file__).parents[2]
EXAMPLES = sorted((ROOT / "examples/records").glob("*.json"))
FORBIDDEN = {"anyOf", "oneOf", "allOf", "not", "if", "then", "else", "minimum", "maximum",
             "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength",
             "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties", "$schema",
             "$id", "title", "format"}


def _schema():
    return build_llm_schema(load_schema("eligibility"))


def _keywords(node, in_properties=False):
    """스키마 키워드만 돈다 (properties의 속성 이름은 키워드가 아니다)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if not in_properties:
                yield k
            yield from _keywords(v, in_properties=(k in ("properties", "$defs") and not in_properties))
    elif isinstance(node, list):
        for v in node:
            yield from _keywords(v)


def test_three_examples_exist():
    assert len(EXAMPLES) == 3


def test_committed_file_is_up_to_date():
    assert LLM_SCHEMA_PATH.read_text(encoding="utf-8") == dump_llm_schema(_schema())


def test_no_anyof_and_no_unsupported_keywords():
    assert FORBIDDEN.isdisjoint(_keywords(_schema()))
    assert schema_metrics(_schema())["anyOf"] == 0


def test_no_recursion():
    schema = _schema()
    defs = schema["$defs"]

    def refs(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "$ref":
                    yield v.rsplit("/", 1)[-1]
                else:
                    yield from refs(v)
        elif isinstance(node, list):
            for v in node:
                yield from refs(v)

    def visit(name, stack):
        assert name not in stack, f"재귀: {stack} -> {name}"
        for r in refs(defs[name]):
            visit(r, (*stack, name))

    for r in refs({k: v for k, v in schema.items() if k != "$defs"}):
        visit(r, ())
    # OR 묶음 멤버는 groups가 없는 별도 정의다
    assert "groups" not in defs["FlatMember"]["properties"]
    assert "groups" in defs["FlatCondition"]["properties"]
    assert defs["FlatMember"]["properties"]["type"]["enum"] == list(CONDITION_FIELDS)
    assert defs["FlatCondition"]["properties"]["type"]["enum"] == [*CONDITION_FIELDS, GROUP_TYPE]


def test_every_object_forbids_additional_properties():
    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for v in node.values():
                yield from objects(v)
        elif isinstance(node, list):
            for v in node:
                yield from objects(v)

    objs = list(objects(_schema()))
    assert len(objs) >= 8
    assert all(o.get("additionalProperties") is False for o in objs)


def test_much_smaller_than_the_old_anyof_schema():
    m = schema_metrics(_schema())
    # 이전(oneOf→anyOf) 스키마: 속성 138개, anyOf 5개(가지 25개+), 22,761 bytes
    assert m["anyOf"] == 0
    assert m["properties"] < 138
    assert m["bytes"] < 22761


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_examples_flattened_are_valid_for_flat_schema(path):
    doc = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator(load_schema("eligibility")).validate(doc)
    Draft202012Validator(_schema()).validate(record_to_flat(doc))


def test_enums_come_from_original_schema():
    schema, original = _schema(), load_schema("eligibility")
    assert schema["properties"]["notice_type"] == original["properties"]["notice_type"]
    assert schema["required"] == ["notice_type", "name"]
    tags = schema["$defs"]["FlatCondition"]["properties"]["tags"]["items"]["enum"]
    assert set(tags) >= set(original["$defs"]["SpecialStatusCondition"]["properties"]["any_of"]
                            ["items"]["enum"])
    assert schema["$defs"]["FlatDuplicateRule"]["properties"]["type"]["enum"] == list(RULE_FIELDS)


def test_drift_between_tables_and_original_schema_is_caught():
    original = load_schema("eligibility")
    original["$defs"]["AgeCondition"]["properties"]["extra_field"] = {"type": "integer"}
    with pytest.raises(ValueError, match="age"):
        build_llm_schema(original)
