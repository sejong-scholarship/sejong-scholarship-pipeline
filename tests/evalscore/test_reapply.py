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


def _reapply(tmp_path, source_dir, text, rec):
    pred, out, gold = tmp_path / "p", tmp_path / "o", tmp_path / "g"
    (gold / source_dir).mkdir(parents=True)
    pred.mkdir()
    (gold / source_dir / "9.txt").write_text(text, encoding="utf-8")
    (pred / "9.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    assert main(["reapply", "--pred", str(pred), "--out", str(out), "--goldset", str(gold)]) == 0
    return json.loads((out / "9.json").read_text(encoding="utf-8"))


def test_reapply_restores_single_group_any_of_moved_by_schema(tmp_path):
    quote = "학업성적이 2021-1학기 평균점수 85점(백분위 점수) 이상"
    member = {"type": "percentile_score", "min": 85, "term": "specific", "year": 2021, "semester": 1,
              "evidence": {"quote": quote}}
    bad_member = {"type": "special_status", "evidence": {"quote": "장애등급판정을 받은 학생"}}
    moved = [{"text": "조건 (스키마 검증 실패, 확인 필요): "
                      + json.dumps({"any_of": [[member]]}, ensure_ascii=False), "evidence": None},
             {"text": "조건 (스키마 검증 실패, 확인 필요): "  # 그룹 안 조건이 타입 정의에 안 맞으면 그대로
                      + json.dumps({"any_of": [[bad_member]]}, ensure_ascii=False), "evidence": None}]
    got = _reapply(tmp_path, "sejong_board", f"제목\n{quote}\n장애등급판정을 받은 학생\n",
                   {"notice_type": "application", "conditions": [], "unparsed": moved})
    assert got["conditions"] == [member]
    assert len(got["unparsed"]) == 1 and "special_status" in got["unparsed"][0]["text"]


def test_reapply_restores_schedule_step_and_removes_placeholder(tmp_path):
    quote = "2021년 11월 1일(월) ~ 19일(금) 오후 4시까지 제출"
    step = {"step": "신청서 제출", "start": "2021-11-01", "end": "2021-11-19T16:00:00+09:00",
            "is_deadline": True}
    wrong = {"step": "발표", "end": "2021-12-02", "is_deadline": False}
    rec = {"notice_type": "application", "source": {"type": "sejong_board", "source_id": "9"},
           "conditions": [],
           "schedule": [{"step": "모집", "is_deadline": False,
                         "evidence": {"quote": "제목입니다", "source_field": "제목"}}],
           "unparsed": [
               {"text": "일정 (원문 근거 검증 실패, 확인 필요): " + json.dumps(step, ensure_ascii=False)
                        + f' (근거 quote에 기준값이 없음: end=2021-11-19 ← "{quote}")', "evidence": None},
               {"text": "일정 (원문 근거 검증 실패, 확인 필요): " + json.dumps(wrong, ensure_ascii=False)
                        + ' (근거 quote에 기준값이 없음: end=2021-12-02 ← "발표는 12월 3일 예정")',
                "evidence": None},
               {"text": "일정 정보 없음 — 원문 확인", "evidence": None}]}
    got = _reapply(tmp_path, "sejong_board", f"제목입니다\n{quote}\n발표는 12월 3일 예정\n", rec)
    assert got["schedule"] == [{**step, "evidence": {"quote": quote}}]
    assert len(got["unparsed"]) == 1 and "발표" in got["unparsed"][0]["text"]


def test_reapply_does_not_restore_llm_schedule_for_kosaf(tmp_path):
    quote = "신청기간 2026년 5월 1일(금) ~ 12일(화)"
    step = {"step": "신청", "start": "2026-05-01", "end": "2026-05-12", "is_deadline": True}
    kosaf_step = {"step": "모집", "start": "2026-05-01", "end": "2026-05-20", "is_deadline": True,
                  "evidence": {"quote": "모집종료일: 2026-05-20", "source_field": "모집종료일"}}
    moved = {"text": "일정 (원문 근거 검증 실패, 확인 필요): " + json.dumps(step, ensure_ascii=False)
                     + f' (근거 quote에 기준값이 없음: end=2026-05-12 ← "{quote}")', "evidence": None}
    rec = {"notice_type": "application", "source": {"type": "kosaf_csv", "source_id": "9"},
           "conditions": [], "schedule": [kosaf_step], "unparsed": [moved]}
    got = _reapply(tmp_path, "kosaf_csv", f"상품명\n{quote}\n모집종료일: 2026-05-20\n", rec)
    assert got["schedule"] == [kosaf_step] and got["unparsed"] == [moved]


def test_reapply_does_not_restore_nested_any_of_or_schema_invalid_step(tmp_path):
    """안쪽 any_of는 그 안 조건 값을 따로 못 보므로, 스키마에 안 맞는 일정 단계는 그대로 둔다."""
    inner = {"any_of": [[{"type": "gpa", "min": 4.0, "scale": 4.5, "term": "prev",
                          "evidence": {"quote": "직전학기 평점 3.0 이상"}}],
                        [{"type": "percentile_score", "min": 80, "term": "prev",
                          "evidence": {"quote": "백분율 80점 이상인 자"}}]],
             "evidence": {"quote": "직전학기 평점 3.0 이상 또는 백분율 80점 이상인 자"}}
    quote = "신청기간 2027년 3월 2일(화) ~ 3월 9일(화)"
    step = {"step": "신청", "start": "2027-03-02T09:00:00+09:00", "end": "2027-03-09", "is_deadline": True}
    moved = [{"text": "조건 (스키마 검증 실패, 확인 필요): "
                      + json.dumps({"any_of": [[inner]]}, ensure_ascii=False), "evidence": None},
             {"text": "일정 (원문 근거 검증 실패, 확인 필요): " + json.dumps(step, ensure_ascii=False)
                      + f' (근거 quote에 기준값이 없음: end=2027-03-09 ← "{quote}")', "evidence": None}]
    rec = {"notice_type": "application", "source": {"type": "sejong_board", "source_id": "9"},
           "conditions": [], "schedule": [], "unparsed": moved}
    text = f"제목\n직전학기 평점 3.0 이상 또는 백분율 80점 이상인 자\n{quote}\n"
    got = _reapply(tmp_path, "sejong_board", text, rec)
    assert got["conditions"] == [] and got["schedule"] == [] and got["unparsed"] == moved


def test_reapply_copies_underscore_files_unchanged(tmp_path):
    pred, out, gold = tmp_path / "p", tmp_path / "o", tmp_path / "g"
    (gold / "sejong_board").mkdir(parents=True)
    pred.mkdir()
    score = {"fields": {"학년": 0.8}}
    (pred / "_score.json").write_text(json.dumps(score), encoding="utf-8")
    assert main(["reapply", "--pred", str(pred), "--out", str(out), "--goldset", str(gold)]) == 0
    assert json.loads((out / "_score.json").read_text(encoding="utf-8")) == score
