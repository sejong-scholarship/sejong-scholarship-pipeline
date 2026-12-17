"""출처 공통 모델(RawNotice)과 공고 종류 분류."""

from datetime import UTC, date, datetime

import pytest

from sejong_pipeline.classify import classify_notice_type
from sejong_pipeline.sources.base import (
    Attachment,
    NoticeRef,
    RawNotice,
    attachment_kind,
    compute_content_hash,
)


def _notice(**kw) -> RawNotice:
    base = {
        "source_type": "sejong_board", "source_id": "1", "url": "https://example.com/1",
        "title": "제목", "department": "학생지원과", "posted_at": date(2026, 11, 20),
        "body_text": "본문", "attachments": [], "fetched_at": datetime(2026, 12, 17, tzinfo=UTC),
    }
    return RawNotice(**{**base, **kw})


@pytest.mark.parametrize("name, kind", [
    ("붙임1. 매뉴얼.pdf", "pdf"), ("신청서.HWP", "hwp"), ("양식.hwpx", "hwpx"),
    ("동의서.docx", "other"), ("이름없음", "other"),
])
def test_attachment_kind(name, kind):
    assert attachment_kind(name) == kind


def test_content_hash_covers_title_body_and_attachment_text():
    a = _notice()
    assert a.content_hash == compute_content_hash(a.title, a.body_text, a.attachments)
    assert len(a.content_hash) == 64
    assert _notice(fetched_at=datetime(2027, 1, 1, tzinfo=UTC)).content_hash == a.content_hash
    assert _notice(body_text="본문 수정").content_hash != a.content_hash
    assert _notice(title="제목(시간변경)").content_hash != a.content_hash
    with_pdf = _notice(attachments=[Attachment("a.pdf", "u", "pdf", text="자격요건")])
    assert with_pdf.content_hash != a.content_hash
    changed_pdf = _notice(attachments=[Attachment("a.pdf", "u", "pdf", text="자격요건 변경")])
    assert changed_pdf.content_hash != with_pdf.content_hash


def test_content_hash_ignores_whitespace_and_skipped_attachments():
    a = _notice(body_text="1. 지원자격\n재학생")
    assert _notice(body_text="1.  지원자격 \n\n재학생 ").content_hash == a.content_hash
    skipped = _notice(body_text="1. 지원자격\n재학생",
                      attachments=[Attachment("x.hwp", "u", "hwp", skipped_reason="unsupported")])
    assert skipped.content_hash == a.content_hash


def test_raw_notice_round_trip():
    n = _notice(attachments=[Attachment("a.pdf", "u", "pdf", text="t"),
                             Attachment("b.hwp", "v", "hwp", skipped_reason="disabled")])
    d = n.to_dict()
    assert d["posted_at"] == "2026-11-20"
    assert d["attachments"][1] == {"name": "b.hwp", "url": "v", "kind": "hwp", "text": None,
                                   "skipped_reason": "disabled"}
    assert RawNotice.from_dict(d) == n


def test_notice_ref_fields():
    ref = NoticeRef(source_type="sejong_board", source_id="896512", url="u", title="t",
                    department="학생지원과", posted_at=date(2026, 11, 20), has_attachments=True,
                    pinned=False)
    assert ref.has_attachments


@pytest.mark.parametrize("title, kind", [
    ("2026-2 성적향상장학금 신청 안내", "application"),
    ("2027학년도 한국지도자육성장학재단 장학생 추천 안내", "application"),
    ("2026 푸른등대 삼성기부장학금 신규장학생 선발안내", "application"),
    ("2026-2 TOPIK Excellence Scholarship - Application Notice", "application"),
    ("2023-2 인문100년 일시지원 장학생 선발 안내(시간변경)", "application"),
    ("2021년 종근당고촌재단 생활비 장학생 모집 공고", "application"),
    ("2026-2 학생회관복지장학금 장학생 선발결과 안내", "result"),
    ("2025학년도 OO재단 최종 합격자 발표", "result"),
    ("2026-1 성적우수장학생 명단 안내", "result"),
    ("2026-2 교내장학금 지급 안내", "payment"),
    ("2026-1 장학금 입금 안내", "payment"),
    ("장학금 환수 안내", "payment"),
    ("2027-1학기 국가근로 장학생 신청 안내", "other"),
    ("2020년 2학기 농촌출신대학생 학자금융자(무이자) 지원 안내", "other"),
    ("2026 장학 설명회 개최", "other"),
    ("장학 만족도 설문조사", "other"),
    ("2026-2 장학 안내", "other"),  # 애매하면 other (관리자 검수)
    ("", "other"),
])
def test_classify_notice_type(title, kind):
    assert classify_notice_type(title) == kind
