"""평평한 LLM 출력 → 원 스키마 레코드 변환 (`flat_to_record`)."""

import json
import pathlib

import pytest

from sejong_pipeline.schema.validate import parse_record
from sejong_pipeline.structuring.flat import flat_to_record, record_to_flat

ROOT = pathlib.Path(__file__).parents[2]
EXAMPLES = sorted((ROOT / "examples/records").glob("*.json"))


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_roundtrip_matches_original(path):
    rec = _load(path)
    flat = record_to_flat(rec)
    assert "source" not in flat and "schema_version" not in flat
    assert "evidence" not in json.dumps(flat)  # 근거는 quote·source_field로 평평하다
    back = flat_to_record(flat, rec["source"])
    assert back == rec
    parse_record(back)


def test_examples_cover_the_hard_shapes():
    text = "".join(p.read_text(encoding="utf-8") for p in EXAMPLES)
    for must in ('"any_of"', '"overrides"', '"duplicate_rules"', '"unparsed"'):
        assert must in text


def _cond(**kw):
    return {"type": "gpa", "min": 3.0, "term": "prev", "quote": "평점 3.0 이상", **kw}


def _convert(conditions=None, rules=None):
    flat = {"notice_type": "application", "name": "x", "conditions": conditions or [],
            "unparsed": [], "tracks": [{"amount_kind": "unknown", "nature": "unknown",
                                       "duplicate_rules": rules or [], "quote": "q q q q q q"}]}
    return flat_to_record(flat)


def test_gpa_scale_is_filled_in():
    rec = _convert([_cond()])
    assert rec["conditions"] == [{"type": "gpa", "min": 3.0, "term": "prev", "scale": 4.5,
                                  "evidence": {"quote": "평점 3.0 이상"}}]


def test_field_not_allowed_for_type_goes_to_unparsed():
    rec = _convert([_cond(values=[1, 2]), _cond(tags=["enrolled"]), _cond(max=5)])
    assert rec["conditions"] == []
    assert len(rec["unparsed"]) == 3
    assert all(u["evidence"] is None and "gpa 조건에 쓸 수 없는 필드" in u["text"]
               for u in rec["unparsed"])
    assert "values" in rec["unparsed"][0]["text"]


def test_bad_override_goes_to_unparsed():
    rec = _convert([_cond(overrides_final_year={"max": 3}), _cond(overrides_five_year={"min": 2})])
    assert len(rec["conditions"]) == 1  # min 덮어쓰기는 gpa에 허용
    assert rec["conditions"][0]["overrides"] == {"five_year": {"min": 2}}
    assert len(rec["unparsed"]) == 1 and "overrides_final_year" in rec["unparsed"][0]["text"]


def test_empty_values_and_null_count_as_unfilled():
    rec = _convert([_cond(values=[], tags=None, names=[], overrides_final_year={})])
    assert len(rec["conditions"]) == 1 and rec["unparsed"] == []


def test_unknown_condition_type_goes_to_unparsed():
    rec = _convert([{"type": "magic", "quote": "마법사만 지원"}])
    assert rec["conditions"] == [] and "magic" in rec["unparsed"][0]["text"]


def test_any_of_group_is_all_or_nothing():
    good = {"type": "any_of", "quote": "A 또는 B 둘 중 하나", "groups": [[_cond()], [_cond(min=80)]]}
    nested = {**good, "groups": [[_cond()], [{"type": "any_of", "quote": "q", "groups": []}]]}
    stray = {**good, "min": 3}
    rec = _convert([good, nested, stray])
    assert len(rec["conditions"]) == 1
    assert rec["conditions"][0]["any_of"][1][0]["min"] == 80
    assert len(rec["unparsed"]) == 2


def test_bad_member_in_group_moves_whole_group():
    bad = {"type": "any_of", "quote": "A 또는 B 둘 중 하나",
           "groups": [[_cond()], [_cond(values=[3])]]}
    rec = _convert([bad])
    assert rec["conditions"] == [] and "any_of" in rec["unparsed"][0]["text"]


def test_duplicate_rule_field_combinations():
    ok = {"type": "exclude_if_other_coverage", "min_ratio": 1, "quote": "전액 수혜자 제외"}
    stray = {"type": "allowed", "max_krw": 100, "quote": "중복 가능 여부 안내"}
    missing = {"type": "living_cap", "quote": "생활비 상한 안내"}
    rec = _convert(rules=[ok, stray, missing])
    assert rec["tracks"][0]["duplicate_rules"] == [
        {"type": "exclude_if_other_coverage", "min_ratio": 1,
         "evidence": {"quote": "전액 수혜자 제외"}}]
    assert len(rec["unparsed"]) == 2 and "중복규칙" in rec["unparsed"][0]["text"]


def test_residence_regions_roundtrip_with_sigungu():
    rec = _convert([{"type": "residence", "names": ["서울특별시", "경기도 수원시"],
                     "basis": "student", "quote": "서울 또는 수원 거주"}])
    assert rec["conditions"][0]["regions"] == [{"sido": "서울특별시"},
                                               {"sido": "경기도", "sigungu": "수원시"}]
    assert record_to_flat(rec)["conditions"][0]["names"] == ["서울특별시", "경기도 수원시"]


def test_non_application_and_missing_parts():
    rec = flat_to_record({"notice_type": "result", "name": "결과 발표"}, {"type": "manual",
                                                                         "source_id": "1"})
    assert rec == {"schema_version": "1", "source": {"type": "manual", "source_id": "1"},
                   "notice_type": "result", "name": "결과 발표"}
    parse_record(rec)


def test_target_term_needs_both():
    assert "target_term" not in flat_to_record({"notice_type": "other", "name": "n",
                                                "target_year": 2027})
    assert flat_to_record({"notice_type": "other", "name": "n", "target_year": 2027,
                           "target_semester": 1})["target_term"] == {"year": 2027, "semester": 1}
