import json
import pathlib

import pytest

from sejong_pipeline.schema.validate import validate

ROOT = pathlib.Path(__file__).parents[2]
FIX = sorted((ROOT / "fixtures/judgment").glob("*.json"))


def test_fixture_count():
    assert len(FIX) >= 18


@pytest.mark.parametrize("path", FIX, ids=lambda p: p.name)
def test_fixture_valid(path):
    fx = json.loads(path.read_text(encoding="utf-8"))
    assert validate("judgment-fixture", fx) == []
    assert validate("profile", fx["profile"]) == []
    for rel in fx["records"].values():
        assert (ROOT / rel).exists()
    assert fx["target"] in fx["records"]
