"""후처리: 근거 대조, unparsed 이동, 실패 사유 분류."""

import copy
import json

from helpers import sample_notice

from sejong_pipeline.schema.validate import normalize_ws, validate
from sejong_pipeline.structuring.flat import record_to_flat
from sejong_pipeline.structuring.mock import build_record
from sejong_pipeline.structuring.postprocess import normalize_schedule_start, process
from sejong_pipeline.structuring.prompt import source_text
from sejong_pipeline.structuring.types import LlmResult


def run(notice, record=None, *, text=None, stop="end_turn"):
    if text is None:
        text = json.dumps(record_to_flat(record), ensure_ascii=False)
    return process(notice, LlmResult(text, stop), normalize_ws(source_text(notice)))


def test_valid_record_passes_untouched():
    n = sample_notice()
    out = run(n, build_record(n))
    assert out.ok and out.reason is None and out.moved == [] and out.quotes_failed == 0
    assert out.quotes_total >= 5
    assert validate("eligibility", out.record) == []


def test_source_is_overwritten_from_notice():
    n = sample_notice()
    rec = build_record(n)
    rec["source"] = {"type": "manual", "source_id": "환각"}
    out = run(n, rec)
    assert out.record["source"] == {"type": "sejong_board", "source_id": "900001",
                                    "url": "https://example.com/n/900001"}


def test_whitespace_differences_in_quote_are_allowed():
    n = sample_notice()
    rec = build_record(n)
    rec["conditions"][1]["evidence"]["quote"] = "2학년   재학생으로\n직전학기"
    out = run(n, rec)
    assert out.quotes_failed == 0 and out.moved == []


def test_bad_quote_condition_moves_to_unparsed():
    n = sample_notice()
    rec = build_record(n)
    rec["conditions"][1]["evidence"]["quote"] = "원문에 없는 문장"
    before = len(rec["conditions"])
    out = run(n, rec)
    assert out.ok and len(out.record["conditions"]) == before - 1
    moved = out.record["unparsed"][-1]
    assert moved["evidence"] is None and "grade_level" in moved["text"]
    assert out.quotes_failed == 1 and out.moved == ["조건:grade_level"]
    assert validate("eligibility", out.record) == []


def test_bad_quote_inside_any_of_moves_whole_group():
    n = sample_notice()
    rec = build_record(n)
    gpa = next(c for c in rec["conditions"] if c["type"] == "gpa")
    rec["conditions"] = [{"any_of": [[gpa], [dict(gpa, min=3.0, evidence={"quote": "없는 말"})]],
                          "evidence": gpa["evidence"]}]
    out = run(n, rec)
    assert out.ok and out.record["conditions"] == [] and len(out.record["unparsed"]) == 1


def test_bad_self_check_and_unparsed_quote():
    n = sample_notice()
    rec = build_record(n)
    rec["self_checks"][0]["evidence"]["quote"] = "없는 문장"
    rec["unparsed"] = [{"text": "토익", "evidence": {"quote": "없는 토익 문장"}}]
    out = run(n, rec)
    assert out.record["self_checks"] == []
    assert any(u["text"] == "토익" and u["evidence"] is None for u in out.record["unparsed"])
    assert out.quotes_failed == 2


def test_duplicate_rule_with_bad_quote_moves():
    n = sample_notice()
    rec = build_record(n)
    rec["tracks"][0]["duplicate_rules"] = [
        {"type": "allowed", "evidence": {"quote": "■ 장학금액 : 50만원"}},
        {"type": "no_double_support", "evidence": {"quote": "이중지원 금지(없는 문장)"}}]
    out = run(n, rec)
    assert [r["type"] for r in out.record["tracks"][0]["duplicate_rules"]] == ["allowed"]
    assert "중복규칙" in out.record["unparsed"][-1]["text"]


def test_unknown_department_code_moves_to_unparsed():
    n = sample_notice(body_text=sample_notice().body_text + "소프트웨어학과 재학생\n")
    rec = build_record(n)
    rec["conditions"].append({"type": "department", "include": ["no_such_dept"],
                              "evidence": {"quote": "소프트웨어학과 재학생"}})
    out = run(n, rec)
    assert all(c["type"] != "department" for c in out.record["conditions"])
    assert "학과 코드 목록에 없음" in out.record["unparsed"][-1]["text"]


def test_schema_violation_in_one_condition_moves_only_it():
    n = sample_notice()
    rec = build_record(n)
    # min·max가 모두 없는 completed_semesters: 평평한 스키마는 모르지만 원 스키마(if/then)는 안다
    rec["conditions"].append({"type": "completed_semesters",
                              "evidence": {"quote": "② 징계사실이 없는 자"}})
    out = run(n, rec)
    assert out.ok and all(c["type"] != "completed_semesters" for c in out.record["conditions"])
    assert any(c["type"] == "gpa" for c in out.record["conditions"])
    assert "스키마 검증 실패" in out.record["unparsed"][-1]["text"]


def test_invalid_whole_record_is_invalid_output():
    n = sample_notice()
    rec = build_record(n)
    rec["category"] = "없는 값"
    out = run(n, rec)
    assert not out.ok and out.reason == "invalid_output"
    for bad in ("", "{not json", "[1,2]"):
        assert run(n, text=bad).reason == "invalid_output"


def test_all_schedule_evidence_bad_is_invalid_output():
    n = sample_notice()
    rec = copy.deepcopy(build_record(n))
    rec["schedule"][0]["evidence"]["quote"] = "없는 일정 문장"
    out = run(n, rec)
    # 근거 없는 날짜는 남기지 않는다 (원래 단계는 unparsed로) — 대신 제목 근거의 일정 없는 단계 + 확인 필요 메모
    assert out.ok and len(out.record["schedule"]) == 1
    step = out.record["schedule"][0]
    assert "start" not in step and "end" not in step and step["is_deadline"] is False
    assert step["evidence"]["source_field"] == "제목"
    assert any("일정 정보 없음" in u["text"] for u in out.record["unparsed"])
    assert validate("eligibility", out.record) == []


def test_missing_required_arrays_become_empty():
    n = sample_notice()
    out = run(n, text=_flat_text(n, lambda f: (f.pop("self_checks", None), f.pop("documents", None))))
    assert out.ok and out.record["self_checks"] == [] and out.record["documents"] == []


def test_refusal_and_truncated():
    n = sample_notice()
    assert process(n, LlmResult(None, "refusal"), "").reason == "refusal"
    assert process(n, LlmResult("{", "max_tokens"), "").reason == "truncated"


def test_non_application_is_hidden():
    n = sample_notice()
    rec = {"schema_version": "1", "source": {"type": "sejong_board", "source_id": "1"},
           "notice_type": "result", "name": "선발 결과"}
    out = run(n, rec)
    assert out.ok and out.hidden and out.reason == "not_application"


def test_application_without_conditions_or_unparsed_is_published_with_check_flag():
    """조건·unparsed가 모두 비면 '조건 없음 = 누구나 지원 가능'으로 보이지 않도록 확인 필요 항목을 넣는다."""
    n = sample_notice()
    rec = build_record(n)
    rec["conditions"], rec["unparsed"], rec["self_checks"] = [], [], []
    out = run(n, rec)
    assert out.ok and not out.hidden
    assert out.record["conditions"] == []
    assert out.record["unparsed"] == [{"text": "자격요건이 추출되지 않음 — 원문 확인 필요",
                                       "evidence": None}]
    assert validate("eligibility", out.record) == []


def test_all_conditions_dropped_also_leaves_unparsed_so_no_placeholder_needed():
    n = sample_notice()
    rec = build_record(n)
    rec["unparsed"] = []
    for c in rec["conditions"]:
        c["evidence"]["quote"] = "원문에 없는 문장입니다"
    out = run(n, rec)
    assert out.record["conditions"] == [] and len(out.record["unparsed"]) == len(rec["conditions"])
    assert all("추출되지 않음" not in u["text"] for u in out.record["unparsed"])


def test_non_application_without_conditions_gets_no_placeholder():
    n = sample_notice()
    rec = {"schema_version": "1", "source": {"type": "sejong_board", "source_id": "1"},
           "notice_type": "result", "name": "선발 결과"}
    assert not run(n, rec).record.get("unparsed")


def test_flat_output_with_wrong_field_for_type_goes_to_unparsed():
    """모델이 gpa 조건에 grade_level 값을 넣은 경우 — 조건은 unparsed, 나머지는 살아남는다."""
    n = sample_notice()
    flat = record_to_flat(build_record(n))
    gpa = next(c for c in flat["conditions"] if c["type"] == "gpa")
    gpa["values"] = [2]
    out = run(n, text=json.dumps(flat, ensure_ascii=False))
    assert out.ok
    assert all(c["type"] != "gpa" for c in out.record["conditions"])
    assert "gpa 조건에 쓸 수 없는 필드" in out.record["unparsed"][-1]["text"]
    assert validate("eligibility", out.record) == []


def test_code_fenced_json_is_accepted_and_garbage_is_invalid_output():
    n = sample_notice()
    body = json.dumps(record_to_flat(build_record(n)), ensure_ascii=False)
    assert run(n, text=f"```json\n{body}\n```").ok
    assert run(n, text='{"notice_type": "application", "conditions": "x"}').reason == "invalid_output"


def test_fence_and_surrounding_chatter_are_stripped():
    n = sample_notice()
    body = json.dumps(record_to_flat(build_record(n)), ensure_ascii=False)
    assert run(n, text=f"JSON은 다음과 같습니다.\n```json\n{body}\n```\n이상입니다.").ok
    assert run(n, text=f"결과: {body} 끝").ok
    assert run(n, text="{깨진 json").reason == "invalid_output"
    assert run(n, text="설명만 있고 JSON 없음").reason == "invalid_output"


KOSAF_BODY = (sample_notice().body_text + "운영기관명: 예시재단\n상품명: 예시 장학금\n"
              "홈페이지 주소: https://example.org/k\n모집시작일: 2026-11-10\n모집종료일: 2026-11-21")


def kosaf_notice(body=KOSAF_BODY, **kw):
    return sample_notice(source="kosaf_api", source_id="abc123", title="예시 장학금",
                         body_text=body, url="https://example.org/k", **kw)


def kosaf_flat(n, schedule):
    rec = build_record(n)
    rec["conditions"] = []
    flat = record_to_flat(rec)
    flat["schedule"] = schedule
    return flat


def test_kosaf_schedule_is_mapped_from_columns_ignoring_llm():
    n = kosaf_notice()
    merged = [{"step": "모집", "start": "2026-11-10", "end": "2026-11-21", "is_deadline": True,
               "quote": "모집시작일: 2026-11-10 모집종료일: 2026-11-21 합쳐진 환각"}]
    out = run(n, text=json.dumps(kosaf_flat(n, merged), ensure_ascii=False))
    assert out.ok, out.detail
    assert out.record["schedule"] == [{
        "step": "모집", "start": "2026-11-10", "end": "2026-11-21", "is_deadline": True,
        "evidence": {"quote": "모집종료일: 2026-11-21", "source_field": "모집종료일"}}]
    assert out.record["source"]["url"] == "https://example.org/k"
    assert validate("eligibility", out.record) == []


def test_kosaf_schedule_empty_from_llm_is_fine_and_missing_start_is_omitted():
    n = kosaf_notice(sample_notice().body_text + "모집종료일: 2026-11-21")
    out = run(n, text=json.dumps(kosaf_flat(n, []), ensure_ascii=False))
    assert out.ok, out.detail
    step = out.record["schedule"][0]
    assert "start" not in step and step["end"] == "2026-11-21" and step["is_deadline"] is True
    assert validate("eligibility", out.record) == []


def test_kosaf_without_period_flags_unparsed():
    n = kosaf_notice(sample_notice().body_text + "상품명: 예시 장학금")
    out = run(n, text=json.dumps(kosaf_flat(n, []), ensure_ascii=False))
    assert out.ok, out.detail
    assert len(out.record["schedule"]) == 1 and "end" not in out.record["schedule"][0]
    assert any("모집 기간 정보 없음" in u["text"] for u in out.record["unparsed"])
    assert validate("eligibility", out.record) == []


def test_sejong_board_schedule_is_untouched():
    n = sample_notice()
    out = run(n, build_record(n))
    assert out.record["schedule"][0]["evidence"]["quote"] != "모집종료일: x"
    assert not any("모집 기간 정보 없음" in u["text"] for u in out.record["unparsed"])


# --- 모델이 낸 빈 값 정리 (r1 평가에서 레코드 전체가 무효가 된 사례) ---

def _flat_text(n, mutate):
    flat = record_to_flat(build_record(n))
    mutate(flat)
    return json.dumps(flat, ensure_ascii=False)


def test_empty_selection_note_is_dropped():
    n = sample_notice()
    out = run(n, text=_flat_text(n, lambda f: f.update(selection_note="")))
    assert out.ok and "selection_note" not in out.record


def test_empty_schedule_gets_placeholder_step_and_unparsed_memo():
    n = sample_notice()
    out = run(n, text=_flat_text(n, lambda f: f.update(schedule=[])))
    assert out.ok
    assert len(out.record["schedule"]) == 1
    assert out.record["schedule"][0]["is_deadline"] is False
    assert any("일정" in u["text"] for u in out.record["unparsed"])
    assert validate("eligibility", out.record) == []


def test_empty_start_end_are_removed_and_empty_step_dropped():
    n = sample_notice()

    def mutate(f):
        f["schedule"][0]["start"] = ""
        f["schedule"].append({"step": "면접", "start": "", "end": "", "is_deadline": False,
                              "quote": "신청기간 : 2027년 2월 1일(월)"})
    out = run(n, text=_flat_text(n, mutate))
    assert out.ok
    assert all(s.get("start") != "" for s in out.record["schedule"])
    assert [s["step"] for s in out.record["schedule"]] == [out.record["schedule"][0]["step"]]


def test_missing_apply_route_kosaf_is_institution():
    n = sample_notice(source="kosaf_api", body_text="모집시작일: 2027-02-01\n모집종료일: 2027-02-10\n")
    out = run(n, text=_flat_text(n, lambda f: f.pop("apply_route")))
    assert out.ok and out.record["apply_route"] == "institution"


def test_missing_apply_route_internal_is_school():
    n = sample_notice()
    out = run(n, text=_flat_text(n, lambda f: f.pop("apply_route")))
    assert out.ok and out.record["apply_route"] == "school"


def test_all_fields_department_condition_is_removed():
    n = sample_notice()
    allf = ["humanities", "social", "natural", "engineering", "arts_sports", "medical", "education"]
    q = "2학년 재학생으로 직전학기"

    def mutate(f):
        f["conditions"].append({"type": "department", "tags": allf, "quote": q})
    out = run(n, text=_flat_text(n, mutate))
    assert not [c for c in out.record["conditions"] if c.get("type") == "department"]


def test_partial_fields_department_condition_is_kept():
    n = sample_notice()
    q = "2학년 재학생으로 직전학기"

    def mutate(f):
        f["conditions"].append({"type": "department", "tags": ["natural", "engineering"], "quote": q})
    out = run(n, text=_flat_text(n, mutate))
    assert [c for c in out.record["conditions"] if c.get("type") == "department"]



def test_schedule_start_with_time_becomes_date_and_record_is_valid():
    n = sample_notice()
    start = record_to_flat(build_record(n))["schedule"][0]["start"]
    out = run(n, text=_flat_text(n, lambda f: f["schedule"][0].update(start=start + "T10:00:00+09:00")))
    assert out.ok, out.detail
    assert out.record["schedule"][0]["start"] == start
    assert "일정:시작 시각 제거" in out.moved
    assert validate("eligibility", out.record) == []


def test_normalize_schedule_start_converts_to_kst_and_leaves_unreadable():
    doc = {"schedule": [{"start": "2024-06-09T23:30:00+00:00"}, {"start": "2024-06-10T10:00:00"},
                        {"start": "2024-06-10"}, {"start": "2019-13-40T10:00"}],
           "tracks": [{"schedule": [{"start": "2024-01-02T09:00:00+09:00"}]}]}
    moved = normalize_schedule_start(doc)
    assert [s["start"] for s in doc["schedule"]] == ["2024-06-10", "2024-06-10", "2024-06-10",
                                                     "2019-13-40T10:00"]
    assert doc["tracks"][0]["schedule"][0]["start"] == "2024-01-02"
    assert moved == ["일정:시작 시각 제거"] * 3


def test_single_group_any_of_is_unwrapped_to_and_instead_of_unparsed():
    """그룹 하나짜리 any_of는 스키마(그룹 2개 이상)에 걸리지만 뜻은 그 그룹 조건들의 AND와 같다."""
    n = sample_notice()
    rec = build_record(n)
    gpa = {"type": "gpa", "term": "prev", "min": 3.5, "scale": 4.5,
           "evidence": {"quote": "직전학기 평점 3.5점 이상인 자"}}
    grade = {"type": "grade_level", "values": [2], "basis": "current",
             "evidence": {"quote": "2학년 재학생으로"}}
    rec["conditions"] = [{"any_of": [[gpa, grade]], "evidence": {"quote": "2학년 재학생으로 직전학기"}}]
    out = run(n, rec)
    assert out.ok and validate("eligibility", out.record) == []
    assert [c["type"] for c in out.record["conditions"]] == ["gpa", "grade_level"]
    assert "조건:any_of(그룹 1개 → AND)" in out.moved
    assert not any("스키마 검증 실패" in u["text"] for u in out.record["unparsed"])


def test_two_group_any_of_is_kept():
    n = sample_notice()
    rec = build_record(n)
    gpa = {"type": "gpa", "term": "prev", "min": 3.5, "scale": 4.5,
           "evidence": {"quote": "직전학기 평점 3.5점 이상인 자"}}
    grade = {"type": "grade_level", "values": [2], "basis": "current",
             "evidence": {"quote": "2학년 재학생으로"}}
    rec["conditions"] = [{"any_of": [[gpa], [grade]], "evidence": {"quote": "2학년 재학생으로 직전학기"}}]
    out = run(n, rec)
    assert out.ok and len(out.record["conditions"]) == 1 and "any_of" in out.record["conditions"][0]


def test_empty_tracks_get_unknown_placeholder_and_memo():
    n = sample_notice()
    out = run(n, text=_flat_text(n, lambda f: f.update(tracks=[])))
    assert out.ok, out.detail
    assert out.record["tracks"] == [{"amount": {"kind": "unknown"}, "nature": "unknown",
                                     "duplicate_rules": [],
                                     "evidence": {"quote": n.title, "source_field": "제목"}}]
    assert any("유형·금액 정보 없음" in u["text"] for u in out.record["unparsed"])
    assert "유형:없음" in out.moved
    assert validate("eligibility", out.record) == []
