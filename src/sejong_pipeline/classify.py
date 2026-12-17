"""공고 종류 분류 (제목 규칙 기반).

`application`(신청·모집 공고)만 LLM 구조화 대상이다 (스키마 spec §8). 규칙에 걸리지 않거나
애매하면 `other`로 두고 관리자가 검수한다. 정규식은 정답셋 통계(scripts/goldset)에 쓴 것과 같다.
"""

import re

from sejong_pipeline.sources.base import NoticeType

RESULT = re.compile(r"결과|합격|선발자|발표|명단")
PAYMENT = re.compile(r"지급|입금|환수|반환")
# 장학 신청 공고가 아닌 글 (근로장학·학자금 대출·설명회·설문 등)
OTHER = re.compile(r"근로|취소|설명회|만족도|설문|수혜|대출|융자|상환|이자|등록절차|심사 기준|미시행")
APPLICATION = re.compile(r"신청|모집|추천|선발\s*(안내|공고)|공고|접수|Application", re.IGNORECASE)


def classify_notice_type(title: str) -> NoticeType:
    if RESULT.search(title):
        return "result"
    if PAYMENT.search(title):
        return "payment"
    if OTHER.search(title):
        return "other"
    return "application" if APPLICATION.search(title) else "other"
