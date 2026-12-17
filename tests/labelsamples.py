"""라벨링 도구 테스트 공용: 원문 예시와 라벨 빌더 (라벨은 임시 폴더에만 쓴다)."""

import copy

SOURCE_TEXT = """2026-2 성적향상장학금 신청 안내
1. 지원자격 : 2학년 이상 재학중인 자
 - 직전학기 성적 : 15학점(최종학년 10학점)이상 취득하고   평점 3.5점 이상인 자
 - 학자금 지원구간 8구간 이하
2. 신청기간 : 2026년 10월 19일(월) ~
   11월 6일(금) 오후4시까지
"""


def ev(quote: str) -> dict:
    return {"quote": quote}


def base(notice_type: str = "application", sid: str = "894852", stype: str = "sejong_board",
         **extra) -> dict:
    doc = {"label_version": "1", "source": {"type": stype, "source_id": sid},
           "labeler": "테스터", "notice_type": notice_type}
    if notice_type == "application":
        doc |= {"conditions": [], "schedule": [], "none": []}
    return doc | extra


GRADE = {"type": "completed_semesters", "min": 2, "evidence": ev("2학년 이상 재학중인 자")}
GPA = {"type": "gpa", "min": 3.5, "scale": 4.5, "term": "prev",
       "overrides": {"final_year": {"min": 3.5}}, "evidence": ev("평점 3.5점 이상인 자")}
CREDITS = {"type": "credits", "min": 15, "scope": "all", "term": "prev",
           "overrides": {"final_year": {"min": 10}},
           "evidence": ev("15학점(최종학년 10학점)이상 취득하고")}
INCOME = {"type": "income", "basis": "kosaf_bracket", "max": 8,
          "evidence": ev("학자금 지원구간 8구간 이하")}
DEADLINE = {"step": "신청", "start": "2026-10-19", "end": "2026-11-06T16:00:00+09:00",
            "is_deadline": True, "evidence": ev("2026년 10월 19일(월) ~")}


def complete_label(**extra) -> dict:
    """학과만 none, 나머지는 조건이 있는 완료 라벨."""
    return copy.deepcopy(base(conditions=[GRADE, GPA, CREDITS, INCOME], schedule=[DEADLINE],
                              none=["department"], **extra))
