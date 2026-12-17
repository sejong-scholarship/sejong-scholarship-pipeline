"""후처리: 근거 대조, unparsed 이동, 실패 사유 분류."""

import copy
import json

from helpers import sample_notice

from sejong_pipeline.schema.validate import normalize_ws, validate
from sejong_pipeline.structuring.flat import record_to_flat
from sejong_pipeline.structuring.mock import build_record
from sejong_pipeline.structuring.postprocess import process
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
    del rec["tracks"]
    out = run(n, rec)
    assert not out.ok and out.reason == "invalid_output"
    for bad in ("", "{not json", "[1,2]"):
        assert run(n, text=bad).reason == "invalid_output"


def test_all_schedule_evidence_bad_is_invalid_output():
    n = sample_notice()
    rec = copy.deepcopy(build_record(n))
    rec["schedule"][0]["evidence"]["quote"] = "없는 일정 문장"
    out = run(n, rec)
    assert not out.ok and out.reason == "invalid_output"  # 신청 공고는 일정 1개 이상 필수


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
    assert run(n, text=f"JSON은 다음과 같습니다: {body}").reason == "invalid_output"
    assert run(n, text='{"notice_type": "application", "conditions": "x"}').reason == "invalid_output"
