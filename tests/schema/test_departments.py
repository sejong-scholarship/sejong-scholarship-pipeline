from sejong_pipeline.schema.departments import (
    find_department,
    load_departments,
    unknown_department_codes,
)

FIELDS = {"humanities", "social", "natural", "engineering", "arts_sports", "medical", "education",
          None}


def test_codes_unique_and_fields_valid():
    deps = load_departments()
    assert len(deps) >= 50
    assert all(d.field in FIELDS for d in deps.values())


def test_known_entries():
    deps = load_departments()
    assert deps["computer_science"].field == "engineering"
    assert deps["computer_science"].college == "인공지능융합대학"
    assert deps["ai_data_science"].name == "인공지능데이터사이언스학과"


def test_alias_lookup():
    assert find_department("콘텐츠소프트웨어학과").code == find_department("소프트웨어학과").code
    assert find_department("컴퓨터 공학과").code == "computer_science"
    assert find_department("없는학과") is None


def test_unknown_codes_in_record():
    rec = {"conditions": [
        {"type": "department", "include": ["computer_science", "nope"], "evidence": {"quote": "x"}},
        {"any_of": [[{"type": "department", "include": ["zzz"], "evidence": {"quote": "y"}}],
                    [{"type": "grade_level", "values": [3], "basis": "current",
                      "evidence": {"quote": "z"}}]],
         "evidence": {"quote": "w"}}]}
    assert sorted(unknown_department_codes(rec)) == ["nope", "zzz"]


def test_program_years():
    deps = load_departments()
    assert all(d.program_years in (4, 5) for d in deps.values())
    assert deps["architecture"].program_years == 5
    assert deps["architectural_engineering"].program_years == 4
    assert deps["computer_science"].program_years == 4
