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


def test_reapply_restores_condition_moved_by_old_value_check(tmp_path):
    pred, out, gold = tmp_path / "p", tmp_path / "o", tmp_path / "g"
    (gold / "sejong_board").mkdir(parents=True)
    pred.mkdir()
    quote = "학년구분: 대학2학기대학3학기대학8학기이상"
    (gold / "sejong_board" / "7.txt").write_text(f"제목\n{quote}\n", encoding="utf-8")
    moved = [
        {"text": '조건 (원문 근거 검증 실패, 확인 필요): {"type": "completed_semesters", "min": 1} '
                 f'(근거 quote에 기준값이 없음: min=1 ← "{quote}")', "evidence": None},
        {"text": '조건 (원문 근거 검증 실패, 확인 필요): {"type": "age", "max": 27} '
                 '(근거 quote에 기준값이 없음: max=27 ← "만 28세 이상자")', "evidence": None}]
    (pred / "7.json").write_text(json.dumps({"notice_type": "application", "conditions": [],
                                             "unparsed": moved}), encoding="utf-8")
    assert main(["reapply", "--pred", str(pred), "--out", str(out), "--goldset", str(gold)]) == 0
    got = json.loads((out / "7.json").read_text(encoding="utf-8"))
    assert got["conditions"] == [{"type": "completed_semesters", "min": 1, "evidence": {"quote": quote}}]
    assert len(got["unparsed"]) == 1 and "age" in got["unparsed"][0]["text"]  # 값이 정말 없는 것은 그대로
    assert got["self_checks"] == [] and got["documents"] == []
