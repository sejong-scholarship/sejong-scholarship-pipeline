"""근거 quote가 조건의 기준값을 실제로 담고 있는지 검증 (잘못된 "지원 가능"이 가장 나쁜 실패)."""

import copy
import json

import pytest
from helpers import sample_notice

from sejong_pipeline.schema.validate import normalize_ws, validate
from sejong_pipeline.structuring.flat import record_to_flat
from sejong_pipeline.structuring.mock import build_record
from sejong_pipeline.structuring.postprocess import process
from sejong_pipeline.structuring.prompt import source_text
from sejong_pipeline.structuring.types import LlmResult


def run(notice, record):
    return process(notice, LlmResult(json.dumps(record_to_flat(record), ensure_ascii=False),
                                    "end_turn"),
                   normalize_ws(source_text(notice)))


def with_conditions(snippets, conditions):
    """원문에 snippets가 모두 있고 conditions만 다른 레코드."""
    n = sample_notice(body_text=sample_notice().body_text + "\n".join(snippets) + "\n")
    rec = copy.deepcopy(build_record(n))
    rec["conditions"] = conditions
    return n, rec


def cond(type_, quote, **body):
    return {"type": type_, **body, "evidence": {"quote": quote}}


GPA = {"term": "prev", "scale": 4.5}

# (조건, quote) — 표기 차이를 허용하며 통과해야 한다
GOOD = [
    cond("gpa", "평점 3.5점 이상", min=3.5, **GPA),
    cond("gpa", "평점 3점 이상인 자", min=3.0, **GPA),
    cond("percentile_score", "백분율 85점 이상", min=85, term="prev"),
    cond("credits", "직전학기 15학점 이상", min=15, term="prev", scope="all"),
    cond("grade_level", "3학년 재학생", values=[3], basis="current"),
    cond("grade_level", "2~4학년 재학생", values=[2, 3, 4], basis="current"),
    cond("grade_level", "2, 3학년 재학생", values=[2, 3], basis="current"),
    cond("completed_semesters", "5학기 이상 이수한 자", min=5),
    # 계산된 값: 대학N학기 = N-1 이수, 신입생 = 0 이수, "N학년 이상" = 범위 확장, 2-1·2-2·3-1 진학생
    cond("completed_semesters", "학년구분: 대학2학기대학3학기대학8학기이상", min=1),
    cond("completed_semesters", "신입생", min=0, max=0) | {"evidence": {"quote": "신입생 대상 장학금"}},
    cond("completed_semesters", "2-1, 2-2, 3-1 진학생", min=2, max=4),
    cond("grade_level", "3학년 이상 재학생", values=[3, 4, 5], basis="current"),
    cond("grade_level", "신입생 대상 장학금", values=[1], basis="current"),
    cond("income", "8구간 이하인 학생", basis="kosaf_bracket", max=8),
    cond("income", "기준중위소득 100% 이하", basis="median_income_pct", max=100),
    cond("age", "만 29세 이하인 자", max=29),
    cond("credits", "직전학기 15학점(최종학년 10학점) 이상", min=15, term="prev", scope="all",
         overrides={"final_year": {"min": 10}}),
    # 쉼표로 나열한 학년은 천 단위 숫자가 아니다
    cond("grade_level", "재학중인 대학교 1,2,3학년생", values=[1, 2, 3], basis="current"),
    # 평점 조건의 학점 등급 (4.5 만점 환산)
    cond("gpa", "각 학기마다 평점 B0이상인 자", min=3.0, **GPA),
    cond("gpa", "직전학기 평점 평균이 B학점 이상", min=3.0, **GPA),
    cond("gpa", "직전 학기 성적 ‘B’학점 이상", min=3.0, **GPA),
    cond("gpa", "지원 직전 학기 성적 C학점 이상", min=2.0, **GPA),
    cond("gpa", "학년 교과목 성적이 평균B+이상", min=3.5, **GPA),
    cond("gpa", "직전학기 성적 A+ 취득자", min=4.5, **GPA),
]


@pytest.mark.parametrize("c", GOOD, ids=lambda c: f"{c['type']}-{c['evidence']['quote']}")
def test_values_present_in_quote_pass(c):
    n, rec = with_conditions([c["evidence"]["quote"]], [c])
    out = run(n, rec)
    assert out.ok and out.record["conditions"] == [c] and out.moved == [], out.moved


def test_quote_without_the_value_moves_to_unparsed_with_original_quote():
    bad = cond("gpa", "평점 3.5점 이상", min=0.5, **GPA)  # 원문은 3.5, 모델은 0.5
    n, rec = with_conditions([bad["evidence"]["quote"]], [bad])
    out = run(n, rec)
    assert out.ok and out.record["conditions"] == []
    moved = out.record["unparsed"][-1]
    assert moved["evidence"] is None and "평점 3.5점 이상" in moved["text"]
    assert out.moved == ["조건:gpa"] and out.quotes_failed == 1
    assert validate("eligibility", out.record) == []


def test_too_short_quote_is_rejected_even_if_it_exists():
    bad = cond("gpa", "이상", min=1.0, **GPA)
    n, rec = with_conditions(["이상"], [bad])
    out = run(n, rec)
    assert out.record["conditions"] == [] and out.record["unparsed"][-1]["evidence"] is None
    short = cond("grade_level", "3학년", values=[3], basis="current")  # 공백 제외 6자 미만
    n, rec = with_conditions(["3학년"], [short])
    assert run(n, rec).record["conditions"] == []


@pytest.mark.parametrize("c", [
    cond("grade_level", "2학년 재학생", values=[3], basis="current"),
    cond("grade_level", "2~3학년 재학생", values=[2, 3, 4], basis="current"),
    cond("credits", "직전학기 15학점(최종학년 5학점) 이상", min=15, term="prev", scope="all",
         overrides={"final_year": {"min": 10}}),
    cond("income", "8구간 이하인 학생", basis="kosaf_bracket", max=7),
    cond("completed_semesters", "5학기 이상 이수한 자", min=5, max=8),
    cond("completed_semesters", "평점 3.5점 이상인 자", min=1),
    cond("grade_level", "평점 3.5점 이상인 자", values=[3, 4], basis="current"),
    cond("gpa", "대학2학기 평점 3.5점 이상", min=4, **GPA),
    cond("age", "만 29세 이하인 자", min=19, max=29),
    cond("percentile_score", "평점 3.5점 이상인 자", min=85, term="prev"),
    # 학점 등급은 평점 조건에서만, 정확한 값으로만 읽는다
    cond("gpa", "직전학기 평점 평균이 B학점 이상", min=3.5, **GPA),
    cond("gpa", "평점 B+ 이상인 자", min=3.0, **GPA),
    cond("gpa", "평점 B- 이상인 자(4.3 만점)", min=3.0, **GPA),
    cond("percentile_score", "직전학기 성적 B학점 이상", min=3, term="prev"),
    cond("grade_level", "재학중인 대학교 1,2,3학년생", values=[123], basis="current"),
    # 성적 낱말이 뒤따르지 않는 영문자는 등급이 아니다
    cond("gpa", "A유형 지원자는 평점 3.0점 이상", min=4.0, **GPA),
    cond("gpa", "A등급 추천자 중 평점 2.5 이상", min=4.0, **GPA),
    cond("gpa", "C형 장학생 평점 2.8 이상", min=2.0, **GPA),
    # 4.3·4.0 만점 표기나 마이너스 등급이 함께 있으면 등급을 4.5 만점으로 환산하지 않는다
    cond("gpa", "4.3 만점 기준 B+ 이상인 자", min=3.5, **GPA),
    cond("gpa", "평점 B+ 이상(/4.3)", min=3.5, **GPA),
    cond("gpa", "평점 B - 이상인 자", min=3.0, **GPA),
], ids=lambda c: f"{c['type']}-{c['evidence']['quote']}")
def test_wrong_values_are_moved(c):
    n, rec = with_conditions([c["evidence"]["quote"]], [c])
    out = run(n, rec)
    assert out.ok and out.record["conditions"] == [] and len(out.moved) == 1


def test_inner_any_of_condition_checked_against_its_own_quote():
    ok = cond("percentile_score", "백분율 85점 이상", min=85, term="prev")
    bad = cond("gpa", "평점 3.5점 이상", min=2.5, **GPA)
    n, rec = with_conditions(["백분율 85점 이상", "평점 3.5점 이상"], [
        {"any_of": [[ok], [bad]], "evidence": {"quote": "백분율 85점 이상 또는 평점 3.5점 이상"}}])
    out = run(n, rec)
    assert out.record["conditions"] == [] and "평점 3.5점 이상" in out.record["unparsed"][-1]["text"]


# --- 금액·비율 ---

def track(quote, amount, rules=()):
    return {"amount": amount, "nature": "unknown", "duplicate_rules": list(rules),
            "evidence": {"quote": quote}}


@pytest.mark.parametrize("value,quote", [
    (1000000, "장학금 100만원 지급"), (1000000, "장학금 1,000,000원 지급"),
    (1000000, "장학금 1000000원 지급"), (500000, "장학금 50만 원 지급"),
    (30000000, "장학금 3천만원 지급"), (120000000, "장학금 1억 2천만원 지급"),
    (1500000, "장학금 150만원 지급"), (15000, "장학금 1만5천원 지급"),
    (3500000, "장학금 350만원 지급"), (2500000, "장학금 250만원 지급"),
])
def test_amount_notations(value, quote):
    n, rec = with_conditions([quote], [])
    rec["tracks"] = [track(quote, {"kind": "fixed_krw", "value": value})]
    out = run(n, rec)
    assert out.ok and out.record["tracks"][0]["amount"]["value"] == value and out.quotes_failed == 0


def test_wrong_amount_drops_track_to_unparsed():
    quote = "장학금 100만원 지급"
    n, rec = with_conditions([quote, "장학금 50만원 지급"], [])
    rec["tracks"] = [track(quote, {"kind": "fixed_krw", "value": 500000})]
    out = run(n, rec)
    # 신청 공고는 유형 1개 이상이 필수라 레코드 전체가 무효(확인 필요)
    assert not out.ok and out.reason == "invalid_output"
    rec["tracks"].append(track("장학금 50만원 지급", {"kind": "fixed_krw", "value": 500000}))
    out = run(n, rec)
    assert out.ok and len(out.record["tracks"]) == 1
    assert "장학금 100만원 지급" in out.record["unparsed"][-1]["text"]


@pytest.mark.parametrize("value,quote,ok", [
    (0.8, "등록금의 80% 지급", True), (0.5, "등록금의 50% 지급", True),
    (1, "등록금 전액 지급", True), (0.8, "등록금의 50% 지급", False),
])
def test_tuition_ratio(value, quote, ok):
    n, rec = with_conditions([quote, "장학금 50만원 지급"], [])
    rec["tracks"] = [track(quote, {"kind": "tuition_ratio", "value": value}),
                     track("장학금 50만원 지급", {"kind": "fixed_krw", "value": 500000})]
    out = run(n, rec)
    assert out.ok and (len(out.record["tracks"]) == (2 if ok else 1))


def test_duplicate_rule_values():
    n, rec = with_conditions(["다른 장학금과 중복 시 등록금의 80% 초과분 제외", "생활비 월 30만원 한도"], [])
    rec["tracks"][0]["duplicate_rules"] = [
        {"type": "exclude_if_other_coverage", "min_ratio": 0.8,
         "evidence": {"quote": "다른 장학금과 중복 시 등록금의 80% 초과분 제외"}},
        {"type": "living_cap", "max_krw": 3000000, "evidence": {"quote": "생활비 월 30만원 한도"}}]
    out = run(n, rec)  # max_krw 300만원은 quote(30만원)에 없다
    assert [r["type"] for r in out.record["tracks"][0]["duplicate_rules"]] == [
        "exclude_if_other_coverage"]
    assert "중복규칙" in out.record["unparsed"][-1]["text"]


# --- 일정 ---

def sched(quote, start, end):
    return {"step": "신청", "start": start, "end": end, "is_deadline": True,
            "evidence": {"quote": quote}}


@pytest.mark.parametrize("quote,start,end,ok", [
    ("2027년 2월 1일(월) ~ 2월 10일(수)", "2027-02-01", "2027-02-10", True),
    ("2월 1일 ~ 10일 오후 4시까지", "2027-02-01", "2027-02-10T16:00:00+09:00", True),
    ("신청기간 2027.2.1 ~ 2027.2.10", "2027-02-01", "2027-02-10", True),
    ("신청기간 2027-02-01 ~ 2027-02-10", "2027-02-01", "2027-02-10", True),
    ("2027년 2월 1일(월) ~ 2월 10일(수)", "2027-02-01", "2027-02-11", False),
    ("신청마감 2월 10일 오후 4시", "2027-02-01", "2027-02-10", False),  # 시작일은 quote에 없다
    ("2027년 2월 1일(월) ~ 2월 10일(수)", None, "2027-03-10", False),
    # 앞 날짜에 요일 괄호가 붙고 뒤 날짜가 월을 물려받는 표기
    ("2027년 2월 1일(월) ~ 10일(수) 오후 4시까지", "2027-02-01", "2027-02-10T16:00:00+09:00", True),
    ("2027년 2월 1일(월) ~ 10일(수) 오후 4시까지", "2027-02-01", "2027-02-11", False),
    # "일"이 빠지고 요일 괄호만 붙은 날짜
    ("2027년 2월 10(수) 오후3시까지", None, "2027-02-10T15:00:00+09:00", True),
    ("2027년 2월 10 오후3시까지", None, "2027-02-10", False),
    # "N월말" = 그 달 말일
    ("12 월말까지 서류제출자", None, "2027-12-31", True),
    ("2월말까지 서류제출", None, "2027-02-28", True),
    ("12 월말까지 서류제출자", None, "2027-12-30", False),
    ("3월말까지 서류제출", None, "2027-04-30", False),  # 다른 달의 말일
    ("2월말까지 서류제출", None, "2028-02-28", False),  # 윤년은 29일
    ("2월말까지 서류제출", None, "2028-02-29", True),
    ("12월말까지 서류제출", "2027-12-31", "2027-12-31", False),  # "N월말"은 마감일에만
])
def test_schedule_dates_must_be_in_quote(quote, start, end, ok):
    n = sample_notice(body_text=sample_notice().body_text + quote + "\n")
    rec = build_record(n)
    step = {"step": "신청", "end": end, "is_deadline": True, "evidence": {"quote": quote}}
    if start:
        step["start"] = start
    rec["schedule"] = [step]
    out = run(n, rec)
    assert out.ok
    if not ok:  # 근거 없는 날짜 단계는 버리고, 제목 근거의 날짜 없는 단계 + 확인 필요 메모로 대체
        assert all("start" not in s and "end" not in s for s in out.record["schedule"])
    else:
        assert [s.get("end") for s in out.record["schedule"]] == [end]
