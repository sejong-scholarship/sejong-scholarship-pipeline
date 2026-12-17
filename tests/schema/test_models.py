import json
import pathlib

import pytest

from sejong_pipeline.schema.models import ScholarshipRecord

EX = pathlib.Path(__file__).parents[2] / "examples/records"


@pytest.mark.parametrize("path", sorted(EX.glob("*.json")), ids=lambda p: p.name)
def test_examples_parse_and_roundtrip(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    rec = ScholarshipRecord.model_validate(raw)
    assert rec.model_dump(mode="json", exclude_none=True) == raw


def test_parse_record_enforces_json_schema():
    from sejong_pipeline.schema.validate import parse_record

    raw = json.loads((EX / "merit-improvement-2026-2.json").read_text(encoding="utf-8"))
    assert isinstance(parse_record(raw), ScholarshipRecord)
    raw["conditions"].append({"type": "gpa", "term": "specific", "min": 3.5, "scale": 4.5,
                              "evidence": {"quote": "x"}})
    ScholarshipRecord.model_validate(raw)  # Pydantic 모델만으로는 if/then 규칙을 못 잡는다
    with pytest.raises(ValueError):
        parse_record(raw)
