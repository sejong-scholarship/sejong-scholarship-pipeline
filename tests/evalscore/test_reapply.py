import json

from sejong_pipeline.eval.__main__ import main

ALL = ["humanities", "social", "natural", "engineering", "arts_sports", "medical", "education"]


def test_reapply_drops_all_field_department(tmp_path):
    pred, out = tmp_path / "p", tmp_path / "o"
    pred.mkdir()
    rec = {"notice_type": "application", "conditions": [
        {"type": "department", "fields": ALL, "evidence": {"quote": "제한 없음 계열"}},
        {"type": "department", "fields": ALL[:2], "evidence": {"quote": "일부 계열만"}}]}
    (pred / "1.json").write_text(json.dumps(rec), encoding="utf-8")
    assert main(["reapply", "--pred", str(pred), "--out", str(out)]) == 0
    got = json.loads((out / "1.json").read_text(encoding="utf-8"))
    assert [c["fields"] for c in got["conditions"]] == [ALL[:2]]
