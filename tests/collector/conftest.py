"""수집기 테스트 공용: 저장된 HTML로 만든 가짜 세종대 사이트 (네트워크 없음)."""

import io
import pathlib
from urllib.parse import parse_qs

import httpx
import pytest

from sejong_pipeline.http_client import PoliteClient

FIXTURES = pathlib.Path(__file__).parents[1] / "fixtures/sejong_board"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def make_pdf(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    """reportlab으로 한글 문단(+표) PDF를 만든다."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table

    font = "HYSMyeongJo-Medium"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    style = getSampleStyleSheet()["Normal"]
    style.fontName = font
    flow = [Paragraph(paragraphs[0], style)]
    if table:
        flow.append(Table(table, style=[("GRID", (0, 0), (-1, -1), 0.5, "black"),
                                        ("FONTNAME", (0, 0), (-1, -1), font)]))
    flow += [Paragraph(p, style) for p in paragraphs[1:]]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build(flow)
    return buf.getvalue()


class FakeSejong:
    """목록·상세는 픽스처 HTML, 첨부는 `downloads[attachNo]`의 (바이트, Content-Type)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.lists = {0: "list_offset_0.html", 10: "list_offset_10.html",
                      800: "list_offset_800.html"}
        self.views: dict[str, str] = {p.stem.removeprefix("view_"): p.name
                                      for p in FIXTURES.glob("view_*.html")}
        self.downloads: dict[str, tuple[bytes, str]] = {}
        self.overrides: dict[str, str] = {}  # articleNo → 바뀐 HTML
        self.list_html: dict[int, str] = {}  # offset → 직접 만든 목록 HTML (lists보다 우선)

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=fixture_text("robots.txt"))
        q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
        html = {"content-type": "text/html; charset=utf-8"}
        mode = q.get("mode")
        if mode == "list":
            offset = int(q.get("article.offset", 0))
            if offset in self.list_html:
                return httpx.Response(200, text=self.list_html[offset], headers=html)
            name = self.lists.get(int(q.get("article.offset", 0)))
            if name is None:
                return httpx.Response(200, text="<html><body><table><tbody></tbody></table>"
                                      "</body></html>", headers=html)
            return httpx.Response(200, text=fixture_text(name), headers=html)
        if mode == "view":
            no = q["articleNo"]
            if no in self.overrides:
                return httpx.Response(200, text=self.overrides[no], headers=html)
            if no in self.views:
                return httpx.Response(200, text=fixture_text(self.views[no]), headers=html)
            return httpx.Response(404)
        if mode == "download":
            got = self.downloads.get(q["attachNo"])
            if got is None:
                return httpx.Response(404)
            return httpx.Response(200, content=got[0], headers={"content-type": got[1]})
        return httpx.Response(404)

    def paths(self) -> list[str]:
        return [r.url.raw_path.decode() for r in self.requests]

    def client(self, **kw) -> PoliteClient:
        return PoliteClient(transport=httpx.MockTransport(lambda req: self.handler(req)), min_intervals={},
                            default_interval=0.0, sleep=lambda s: None, **kw)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """테스트에서 실제 네트워크 요청이 나가면 실패시킨다 (가짜 transport만 허용)."""
    def refuse(self, request):
        raise AssertionError(f"테스트에서 실제 네트워크 요청: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    """CLI가 `.env`·`DATABASE_URL`로 개발 DB에 쓰지 않도록: 빈 폴더에서 실행하고 환경변수를 지운다."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY", raising=False)


@pytest.fixture
def fake_sejong() -> FakeSejong:
    return FakeSejong()


def make_list_html(rows: list[tuple[str, str, str, bool, bool]], last_offset: int = 0) -> str:
    """(articleNo, 제목, YYYY.MM.DD, 공지 여부, 첨부 여부) → 목록 페이지 HTML (픽스처와 같은 구조)."""
    trs = []
    for no, title, day, pinned, has_file in rows:
        file_box = '<p class="b-file"><span>첨부파일</span></p>' if has_file else ""
        trs.append(
            f'<tr class="{"b-top-box" if pinned else ""}"><td class="b-td-title">'
            f'<div class="b-title-box"><a href="?mode=view&amp;articleNo={no}&amp;article.offset=0">'
            f'<span class="b-title">{title}</span></a><div class="b-etc-box">{file_box}</div></div>'
            f'<div class="b-m-con"><span class="b-writer">학생지원과</span>'
            f'<span class="b-date">{day}</span></div></td></tr>')
    paging = (f'<div class="b-paging"><ul><li class="last pager"><a href="?mode=list&amp;'
              f'articleLimit=10&amp;article.offset={last_offset}">끝</a></li></ul></div>')
    return f"<html><body><table><tbody>{''.join(trs)}</tbody></table>{paging}</body></html>"
