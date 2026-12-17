import copy
import json
import pathlib

import pytest

from sejong_pipeline.schema.validate import validate

EX = pathlib.Path(__file__).parents[2] / "examples/records"


def load(name):
    return json.loads((EX / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["merit-improvement-2026-2.json",
                                  "stem-temporary-2026-2.json",
                                  "leader-foundation-2027.json"])
def test_examples_valid(name):
    assert validate("eligibility", load(name)) == []


def test_result_notice_minimal_valid():
    doc = {"schema_version": "1", "notice_type": "result",
           "name": "2026-2 성적향상장학금 선발결과 안내",
           "source": {"type": "sejong_board", "source_id": "896032",
                      "url": "https://www.sejong.ac.kr/kor/intro/notice7.do?mode=view&articleNo=896032"}}
    assert validate("eligibility", doc) == []


def test_application_requires_tracks():
    doc = load("merit-improvement-2026-2.json")
    del doc["tracks"]
    assert validate("eligibility", doc) != []


def test_nested_any_of_rejected():
    doc = load("stem-temporary-2026-2.json")
    group = next(c for c in doc["conditions"] if "any_of" in c)
    group["any_of"][0].append(copy.deepcopy(group))
    assert validate("eligibility", doc) != []


def test_any_of_needs_two_groups():
    doc = load("stem-temporary-2026-2.json")
    group = next(c for c in doc["conditions"] if "any_of" in c)
    group["any_of"] = group["any_of"][:1]
    assert validate("eligibility", doc) != []


def test_unknown_condition_type_rejected():
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"].append({"type": "toeic", "min": 900, "evidence": {"quote": "TOEIC 900"}})
    assert validate("eligibility", doc) != []


def test_condition_requires_evidence():
    doc = load("merit-improvement-2026-2.json")
    del doc["conditions"][0]["evidence"]
    assert validate("eligibility", doc) != []


def test_specific_term_requires_year_semester():
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"].append({"type": "gpa", "term": "specific", "min": 3.5, "scale": 4.5,
                              "evidence": {"quote": "x"}})
    assert validate("eligibility", doc) != []


def test_overrides_only_final_year_and_five_year():
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"][1]["overrides"] = {"transfer": {"min": 12}}
    assert validate("eligibility", doc) != []
    doc["conditions"][1]["overrides"] = {"five_year": {"min": 12}}
    assert validate("eligibility", doc) == []


def test_grade_level_five_year_override():
    doc = load("leader-foundation-2027.json")
    cond = next(c for c in doc["conditions"] if c.get("type") == "grade_level")
    assert cond["overrides"] == {"five_year": {"values": [4]}}
    assert validate("eligibility", doc) == []


@pytest.mark.parametrize("cond, overrides", [
    ({"type": "grade_level", "values": [3], "basis": "current"}, {"five_year": {"min": 4}}),
    ({"type": "credits", "term": "prev", "min": 15, "scope": "all"},
     {"final_year": {"values": [4]}}),
    ({"type": "enrollment", "statuses": ["enrolled"]}, {"final_year": {"statuses": ["on_leave"]}}),
])
def test_override_fields_match_condition_type(cond, overrides):
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"].append({**cond, "overrides": overrides, "evidence": {"quote": "x"}})
    assert validate("eligibility", doc) != []


@pytest.mark.parametrize("kind", ["fixed_krw", "tuition_ratio"])
def test_amount_value_required(kind):
    doc = load("merit-improvement-2026-2.json")
    doc["tracks"][0]["amount"] = {"kind": kind}
    assert validate("eligibility", doc) != []


def test_unparsed_evidence_nullable():
    doc = load("merit-improvement-2026-2.json")
    doc["unparsed"].append({"text": "근거 확인 실패 조건(gpa)", "evidence": None})
    assert validate("eligibility", doc) == []


@pytest.mark.parametrize("cond", [
    {"type": "department"},
    {"type": "age"},
    {"type": "completed_semesters"},
    {"type": "university"},
])
def test_condition_without_criteria_rejected(cond):
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"].append({**cond, "evidence": {"quote": "x"}})
    assert validate("eligibility", doc) != []


@pytest.mark.parametrize("final_year", [{"foo": "bar"}, {"min": "ten"}])
def test_overrides_final_year_content_checked(final_year):
    doc = load("merit-improvement-2026-2.json")
    doc["conditions"][3]["overrides"] = {"final_year": final_year}
    assert validate("eligibility", doc) != []


def test_tuition_ratio_value_at_most_one():
    doc = load("merit-improvement-2026-2.json")
    doc["tracks"][0]["amount"] = {"kind": "tuition_ratio", "value": 50}
    assert validate("eligibility", doc) != []
