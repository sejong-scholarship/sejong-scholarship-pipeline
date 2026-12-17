"""PR #10 리뷰 지적: 채점기·비교 보강."""


from labelsamples import CREDITS, DEADLINE, GPA, GRADE, INCOME, base, complete_label, ev
from test_goldset_label_score import pred_record, write

from sejong_pipeline.eval import __main__ as cli
from sejong_pipeline.eval import score as sc


def _score(tmp_path, label, pred):
    write(tmp_path / "l", label)
    write(tmp_path / "p", pred)
    return sc.score(tmp_path / "l", tmp_path / "p")


# 1. 예측 notice_type이 application이 아니면 5필드 모두 오답
def test_non_application_prediction_is_wrong_on_all_fields(tmp_path):
    label = base(conditions=[], schedule=[], none=["grade", "department", "grades", "income", "schedule"])
    r = _score(tmp_path, label, {"notice_type": "result", "conditions": [], "schedule": []})
    assert all(r.correct[f] == 0 for f in sc.FIELDS)
    assert all(len(r.wrong[f]) == 1 for f in sc.FIELDS)


# 2. 시각 있는 날짜는 KST 날짜로
def test_day_converts_to_kst_and_handles_z():
    assert sc._day("2026-11-06") == "2026-11-06"
    assert sc._day("2026-11-06T16:00:00+09:00") == "2026-11-06"
    assert sc._day("2026-11-06T16:00:00Z") == "2026-11-07"  # 16:00Z = 다음날 01:00 KST
    assert sc._day("2026-11-06T20:00:00-05:00") == "2026-11-07"
    assert sc._day("2026-11-06T16:00:00") == "2026-11-06"  # 시각대 없으면 KST로 본다
    assert sc._day(None) is None and sc._day("") is None


def test_deadline_with_utc_timestamp_matches_kst_label(tmp_path):
    label = complete_label()  # 마감 2026-11-06T16:00+09:00
    pred = pred_record(label)
    pred["schedule"] = [{**DEADLINE, "end": "2026-11-06T07:00:00Z"}]
    assert _score(tmp_path, label, pred).correct["신청기간"] == 1


# 3. term이 specific이 아니면 year·semester 무시, grade_level.basis 무시
def test_year_semester_ignored_unless_specific(tmp_path):
    label = complete_label()
    pred = pred_record(label)
    pred["conditions"] = [GRADE, {**GPA, "year": 2026, "semester": 1}, CREDITS, INCOME]
    assert _score(tmp_path, label, pred).correct["성적"] == 1
    spec = {**GPA, "term": "specific", "year": 2026, "semester": 1}
    spec2 = {**spec, "semester": 2}
    assert sc.extract({"conditions": [spec]}, "성적") != sc.extract({"conditions": [spec2]}, "성적")


def test_grade_level_basis_ignored():
    a = {"type": "grade_level", "values": [3], "basis": "current", "evidence": ev("x")}
    b = {**a, "basis": "next_term"}
    assert sc.extract({"conditions": [a]}, "학년") == sc.extract({"conditions": [b]}, "학년")
    c = {**a, "values": [4]}
    assert sc.extract({"conditions": [a]}, "학년") != sc.extract({"conditions": [c]}, "학년")


# 4. 읽지 못한 JSON은 오류
def test_unreadable_label_is_reported_and_cli_fails(tmp_path, capsys):
    write(tmp_path / "l", complete_label(), "1")
    bad = tmp_path / "l" / "sejong_board" / "2.json"
    bad.write_text("{깨짐", encoding="utf-8")
    write(tmp_path / "p", pred_record(complete_label()), "1")
    r = sc.score(tmp_path / "l", tmp_path / "p")
    assert len(r.load_errors) == 1 and "2.json" in str(r.load_errors[0][0])
    code = cli.main(["score", "--labels", str(tmp_path / "l"), "--pred", str(tmp_path / "p")])
    cap = capsys.readouterr()
    assert code != 0 and "2.json" in cap.err + cap.out


def test_strict_fails_on_incomplete_or_broken(tmp_path):
    write(tmp_path / "l", complete_label(), "1")
    write(tmp_path / "p", pred_record(complete_label()), "1")
    args = ["score", "--labels", str(tmp_path / "l"), "--pred", str(tmp_path / "p")]
    assert cli.main(args) == 0 and cli.main([*args, "--strict"]) == 0
    write(tmp_path / "l", base(conditions=[GRADE], none=[]), "2")  # 미완료
    assert cli.main(args) == 0
    assert cli.main([*args, "--strict"]) == 1


def test_strict_fails_on_non_dict_json(tmp_path):
    write(tmp_path / "l", complete_label(), "1")
    write(tmp_path / "p", pred_record(complete_label()), "1")
    (tmp_path / "l" / "sejong_board" / "3.json").write_text("[1]", encoding="utf-8")
    args = ["score", "--labels", str(tmp_path / "l"), "--pred", str(tmp_path / "p")]
    assert cli.main(args) != 0
    assert cli.main([*args, "--strict"]) == 1


# 5. special_status any_of 키 회귀
def test_special_status_any_of_key_is_not_treated_as_group():
    status = {"type": "special_status", "any_of": ["disabled"], "evidence": ev("장애인")}
    rec = {"conditions": [status, GRADE]}
    assert sc.extract(rec, "학년") == sc.extract({"conditions": [GRADE]}, "학년")
    assert sc.extract(rec, "성적") == frozenset()
    group = {"any_of": [[GPA, status], [INCOME]], "evidence": ev("또는")}
    assert sc.extract({"conditions": [group]}, "성적") != frozenset()
    assert sc.extract({"conditions": [group]}, "학년") == frozenset()


# 6. agree: notice_type이 다르면 불일치
def test_agree_counts_notice_type_mismatch_as_disagreement(tmp_path):
    write(tmp_path / "a", complete_label(), "1")
    write(tmp_path / "b", base("result", sid="1"), "1")
    r = sc.agree(tmp_path / "a", tmp_path / "b")
    assert r.compared == 1 and r.skipped == []
    assert all(r.agree[f] == 0 for f in sc.FIELDS)
    assert {d.field for d in r.diffs} == set(sc.FIELDS)
    assert "notice_type" in r.diffs[0].a + r.diffs[0].b


def test_agree_header_shows_one_sided_complete_count(tmp_path):
    write(tmp_path / "a", complete_label(), "1")
    write(tmp_path / "b", base(conditions=[GRADE], none=[]), "1")  # 한쪽만 완료
    r = sc.agree(tmp_path / "a", tmp_path / "b")
    assert r.compared == 0 and len(r.skipped) == 1
    text = sc.format_agree(r)
    assert "한쪽만 완료 1건" in text.splitlines()[0]


def test_agree_reports_unreadable_files(tmp_path, capsys):
    write(tmp_path / "a", complete_label(), "1")
    write(tmp_path / "b", complete_label(), "1")
    (tmp_path / "b" / "sejong_board" / "2.json").write_text("{", encoding="utf-8")
    code = cli.main(["agree", "--a", str(tmp_path / "a"), "--b", str(tmp_path / "b")])
    assert code != 0 and "2.json" in capsys.readouterr().out
