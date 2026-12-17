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
