"""세종대 장학 게시판: 목록 파싱·본문 추출·첨부 링크 (저장된 HTML 픽스처)."""

import pathlib
from datetime import date

import pytest
from conftest import fixture_text

from sejong_pipeline.sources.sejong_board import (
    BASE_URL,
    SejongBoardSource,
    extract_attachments,
    extract_view,
    parse_last_offset,
    parse_list,
)

GOLDSET = pathlib.Path(__file__).parents[2] / "eval/goldset/sejong_board"


def test_parse_list_first_page():
    refs = parse_list(fixture_text("list_offset_0.html"))
    assert len(refs) == 11
    pinned = refs[0]
    assert (pinned.source_id, pinned.pinned, pinned.has_attachments) == ("896882", True, True)
    assert pinned.title == "2027-1학기 국가근로 장학생 신청 안내"
    assert pinned.department == "학생지원처"
    assert pinned.posted_at == date(2026, 11, 23)
    first = refs[1]
    assert (first.source_id, first.pinned, first.has_attachments) == ("897993", False, False)
    assert first.url == BASE_URL + "?mode=view&articleNo=897993"
    assert first.source_type == "sejong_board"
    assert {r.source_id for r in refs if r.has_attachments} >= {"897688", "896512"}


def test_parse_last_offset():
    assert parse_last_offset(fixture_text("list_offset_0.html")) == 800
    assert parse_last_offset("<html></html>") is None


@pytest.mark.parametrize("no", ["894852", "896512", "810931", "810632"])
def test_extract_view_matches_goldset_text(no):
    """최소화한 픽스처에서 뽑은 본문이 정답셋 원문(.txt, 원본 HTML에서 추출)과 같다."""
    view = extract_view(fixture_text(f"view_{no}.html"))
    expected = (GOLDSET / f"{no}.txt").read_text(encoding="utf-8")
    assert "\n".join([view["title"], *view["lines"]]) + "\n" == expected


def test_extract_view_drops_english_and_keeps_table():
    view = extract_view(fixture_text("view_894852.html"))
    body = "\n".join(view["lines"])
    assert " | " in body
    assert "Eligibility" not in body
    assert view["writer"] == "학생지원과"


def test_extract_attachments():
    url = BASE_URL + "?mode=view&articleNo=810931"
    atts = extract_attachments(fixture_text("view_810931.html"), url)
    assert [a.kind for a in atts] == ["pdf", "other", "pdf"]
    assert atts[0].url == BASE_URL + "?mode=download&articleNo=810931&attachNo=220352"
    assert all(a.text is None and a.skipped_reason is None for a in atts)
    hwp = extract_attachments(fixture_text("view_810632.html"), url)
    assert [a.kind for a in hwp] == ["hwp", "hwp"]
    assert extract_attachments(fixture_text("list_offset_0.html"), url) == []


def test_list_notices_dedups_pinned_and_respects_max_pages(fake_sejong):
    src = SejongBoardSource(fake_sejong.client())
    refs = list(src.list_notices(max_pages=2))
    ids = [r.source_id for r in refs]
    assert len(ids) == len(set(ids)) == 21  # 11 + 11 - 공지 중복 1
    assert ids.count("896882") == 1
    assert [p for p in fake_sejong.paths() if "mode=list" in p] == [
        "/kor/intro/notice7.do?mode=list&articleLimit=10&article.offset=0",
        "/kor/intro/notice7.do?mode=list&articleLimit=10&article.offset=10",
    ]


def test_list_notices_stops_at_since(fake_sejong):
    src = SejongBoardSource(fake_sejong.client())
    refs = list(src.list_notices(since=date(2026, 9, 1)))
    assert refs and all(r.posted_at >= date(2026, 9, 1) for r in refs)
    # 2페이지(2026-08 글 포함)에서 경계를 넘었으므로 3페이지는 요청하지 않는다
    assert not any("article.offset=20" in p for p in fake_sejong.paths())


def test_list_notices_stops_at_empty_page(fake_sejong):
    fake_sejong.lists = {0: "list_offset_0.html"}
    src = SejongBoardSource(fake_sejong.client())
    refs = list(src.list_notices(max_pages=5))
    assert len(refs) == 11
    assert sum("mode=list" in p for p in fake_sejong.paths()) == 2


def test_fetch_notice_without_attachments_enabled(fake_sejong):
    src = SejongBoardSource(fake_sejong.client())
    ref = next(r for r in parse_list(fixture_text("list_offset_0.html")) if r.source_id == "896512")
    notice = src.fetch_notice(ref)
    assert notice.source_id == "896512"
    assert notice.title == "2026-2 국가이공계 일시지원 장학생 선발 안내"
    assert notice.department == "학생지원과"
    assert notice.posted_at == date(2026, 11, 20)
    assert notice.body_text.startswith("2026-2 국가이공계 일시지원 장학생 선발 안내\n")
    assert [(a.kind, a.skipped_reason) for a in notice.attachments] == [("pdf", "disabled")]
    assert notice.fetched_at is not None and len(notice.content_hash) == 64
    assert not any("mode=download" in p for p in fake_sejong.paths())
