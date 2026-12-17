"""첨부파일: 스위치(기본 꺼짐)·신청 공고만·PDF만·크기/형식 확인·pdfplumber 추출."""

import logging

from conftest import make_pdf

from sejong_pipeline.attachments import AttachmentProcessor, pdf_to_text
from sejong_pipeline.sources.base import Attachment
from sejong_pipeline.sources.sejong_board import BASE_URL


def _att(no: str, name: str = "붙임1. 매뉴얼.pdf", kind: str = "pdf") -> Attachment:
    return Attachment(name, f"{BASE_URL}?mode=download&articleNo=1&attachNo={no}", kind)


PDF = make_pdf(["1. 지원자격 안내", "문의: 학생지원과"], table=[["구분", "기준"], ["성적", "3.5 이상"]])


def test_pdf_to_text_keeps_table_rows_in_order():
    text = pdf_to_text(PDF)
    assert text.splitlines() == ["1. 지원자격 안내", "구분 | 기준", "성적 | 3.5 이상",
                                 "문의: 학생지원과"]


def test_disabled_by_default_makes_no_requests(fake_sejong):
    proc = AttachmentProcessor(fake_sejong.client())
    out = proc.process([_att("1"), _att("2", "신청서.hwp", "hwp")], "application")
    assert [a.skipped_reason for a in out] == ["disabled", "disabled"]
    assert fake_sejong.requests == []


def test_enabled_downloads_pdf_only_for_application(fake_sejong, caplog):
    fake_sejong.downloads["1"] = (PDF, "application/pdf")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    with caplog.at_level(logging.WARNING):
        out = proc.process([_att("1"), _att("2", "신청서.hwp", "hwp"),
                            _att("3", "양식.hwpx", "hwpx"), _att("4", "동의서.docx", "other")],
                           "application")
    assert "성적 | 3.5 이상" in out[0].text and out[0].skipped_reason is None
    assert [a.skipped_reason for a in out[1:]] == ["unsupported"] * 3
    assert [p for p in fake_sejong.paths() if "download" in p] == [
        "/kor/intro/notice7.do?mode=download&articleNo=1&attachNo=1"]
    assert "ADR-009" in caplog.text


def test_enabled_skips_non_application(fake_sejong):
    fake_sejong.downloads["1"] = (PDF, "application/pdf")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    for kind in ("result", "payment", "other"):
        assert proc.process([_att("1")], kind)[0].skipped_reason == "not_application"
    assert fake_sejong.requests == []


def test_rejects_non_pdf_bytes_and_bad_content_type(fake_sejong):
    fake_sejong.downloads["1"] = (b"<html>login</html>", "application/pdf")
    fake_sejong.downloads["2"] = (PDF, "text/html")
    fake_sejong.downloads["3"] = (PDF, "application/octet-stream")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    out = proc.process([_att("1"), _att("2"), _att("3")], "application")
    assert [a.skipped_reason for a in out] == ["not_pdf", "not_pdf", None]


def test_size_limit(fake_sejong):
    fake_sejong.downloads["1"] = (PDF, "application/pdf")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True, max_bytes=100)
    assert proc.process([_att("1")], "application")[0].skipped_reason == "too_large"


def test_download_or_parse_failure_is_recorded(fake_sejong):
    fake_sejong.downloads["2"] = (b"%PDF-1.4 broken", "application/pdf")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    out = proc.process([_att("1"), _att("2")], "application")  # 1은 404
    assert out[0].skipped_reason == "download_failed"
    assert out[1].skipped_reason == "parse_failed"


def test_image_only_pdf_marked_no_text(fake_sejong):
    from io import BytesIO

    from reportlab.pdfgen import canvas
    buf = BytesIO()
    c = canvas.Canvas(buf)
    c.rect(10, 10, 100, 100, fill=1)
    c.save()
    fake_sejong.downloads["1"] = (buf.getvalue(), "application/pdf")
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    att = proc.process([_att("1")], "application")[0]
    assert (att.text, att.skipped_reason) == ("", "no_text")


def test_enabled_never_downloads_outside_sejong(fake_sejong):
    """본문 HTML에 다른 호스트 링크가 첨부로 섞여 있어도 받지 않는다 (robots 예외는 세종대 첨부만)."""
    proc = AttachmentProcessor(fake_sejong.client(), enabled=True)
    out = proc.process([Attachment("a.pdf", "https://files.example.com/a.pdf", "pdf"),
                        Attachment("b.pdf", "http://www.sejong.ac.kr/_attach/b.pdf", "pdf")],
                       "application")
    assert [a.skipped_reason for a in out] == ["external_link", "external_link"]
    assert fake_sejong.requests == []
