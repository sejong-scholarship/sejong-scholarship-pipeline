"""세종대 장학 게시판 (`https://www.sejong.ac.kr/kor/intro/notice7.do`).

목록 `?mode=list&articleLimit=10&article.offset=N`, 상세 `?mode=view&articleNo=ID`,
첨부 `?mode=download&articleNo=ID&attachNo=K` (robots.txt 금지 → ADR-009 스위치로만).
요청은 `PoliteClient`로만 보낸다 (Crawl-delay 10초).

본문 추출 규칙은 정답셋 원문 추출(scripts/goldset/fetch_sejong_board.py)과 같다:
`.b-view-common-wrap`의 `.b-content-box`만, 머리(작성자·등록일)·Prev/Next·첨부 박스 제외,
표는 행마다 ` | `, 한국어 뒤에 붙는 영문 번역 단락 제거.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup, NavigableString, Tag

from sejong_pipeline.attachments import AttachmentProcessor
from sejong_pipeline.classify import classify_notice_type
from sejong_pipeline.http_client import PoliteClient
from sejong_pipeline.sources.base import Attachment, NoticeRef, RawNotice, attachment_kind

SOURCE_TYPE = "sejong_board"
BASE_URL = "https://www.sejong.ac.kr/kor/intro/notice7.do"
PAGE_SIZE = 10
LIST_URL = BASE_URL + "?mode=list&articleLimit=10&article.offset={offset}"
VIEW_URL = BASE_URL + "?mode=view&articleNo={article_no}"


def _text(node) -> str:
    return " ".join(node.get_text(" ").split()) if node else ""


def _parse_date(s: str) -> date | None:
    m = re.search(r"(\d{4})[.-](\d{1,2})[.-](\d{1,2})", s)
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


# ---------- 목록 ----------

def parse_list(html: str) -> list[NoticeRef]:
    soup = BeautifulSoup(html, "html.parser")
    refs = []
    for tr in soup.select("table tbody tr"):
        a = tr.select_one(".b-title-box a[href*='articleNo=']")
        if a is None:
            continue
        m = re.search(r"articleNo=(\d+)", a["href"])
        if m is None:
            continue
        title = a.select_one(".b-title")
        refs.append(NoticeRef(
            source_type=SOURCE_TYPE,
            source_id=m.group(1),
            url=VIEW_URL.format(article_no=m.group(1)),
            title=_text(title or a),
            department=_text(tr.select_one(".b-m-con .b-writer")),
            posted_at=_parse_date(_text(tr.select_one(".b-m-con .b-date"))),
            has_attachments=tr.select_one(".b-etc-box .b-file") is not None,
            pinned="b-top-box" in (tr.get("class") or []),
        ))
    return refs


def parse_last_offset(html: str) -> int | None:
    soup = BeautifulSoup(html, "html.parser")
    a = soup.select_one(".b-paging .last a[href]")
    m = re.search(r"article\.offset=(\d+)", a["href"]) if a else None
    return int(m.group(1)) if m else None


# ---------- 상세 ----------

BODY_STOP = re.compile(r"^(이전글|다음글|Prev|Next|목록)\b")
TITLE_LINE = re.compile(r"^(작성자|작성부서|등록일|작성일|조회수|조회)\s*[:：]?")
HANGUL = re.compile(r"[가-힣]")
LATIN = re.compile(r"[A-Za-z]")
BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol", "dl", "dt",
              "dd", "section", "article", "blockquote", "pre"}


def _block_lines(node) -> list[str]:
    """블록 요소 단위로 줄을 나눈다. 표는 행마다 셀을 ` | `로 잇는다."""
    lines: list[str] = []
    buf: list[str] = []

    def flush():
        text = " ".join("".join(buf).split())
        if text:
            lines.append(text)
        buf.clear()

    def walk(n):
        if isinstance(n, NavigableString):
            if n.__class__.__name__ in ("Comment", "Script", "Stylesheet"):
                return
            buf.append(str(n))
            return
        if not isinstance(n, Tag) or n.name in ("script", "style", "noscript", "button"):
            return
        if n.name == "table":
            flush()
            for tr in n.find_all("tr"):
                cells = [_text(c) for c in tr.find_all(["td", "th"], recursive=False)]
                cells = [c for c in cells if c]
                if cells:
                    lines.append(" | ".join(cells))
            return
        if n.name == "br":
            flush()
            return
        block = n.name in BLOCK_TAGS
        if block:
            flush()
        for child in n.children:
            walk(child)
        if block:
            flush()

    walk(node)
    flush()
    return lines


def is_english_line(line: str) -> bool:
    """한글이 없고 영문 글자가 10자 이상인 줄."""
    return not HANGUL.search(line) and len(LATIN.findall(line)) >= 10


def drop_english_translation(lines: list[str]) -> list[str]:
    """한국어 본문 뒤에 붙는 영문 번역 단락을 뺀다.

    영문 줄에서 시작해 그 뒤(글자가 있는 줄 기준) 70% 이상이 한글 없는 줄이면 그 지점부터
    끝까지를 번역으로 본다. 한국어 본문 중간의 짧은 영문 줄(URL 등)은 남는다.
    """
    for i, line in enumerate(lines):
        if not is_english_line(line):
            continue
        rest = [x for x in lines[i:] if HANGUL.search(x) or LATIN.search(x)]
        if sum(not HANGUL.search(x) for x in rest) >= 0.7 * len(rest):
            return lines[:i]
    return lines


def _view_wrap(soup: BeautifulSoup) -> Tag:
    wrap = soup.select_one(".b-view-common-wrap") or soup.select_one(".b-view-wrap")
    if wrap is None:
        raise ValueError("본문 컨테이너(b-view-common-wrap)를 찾지 못함")
    return wrap


def extract_view(html: str) -> dict:
    """상세 페이지 HTML → 제목·작성부서·게시일(YYYY-MM-DD)·본문 줄."""
    soup = BeautifulSoup(html, "html.parser")
    wrap = _view_wrap(soup)
    title = _text(wrap.select_one(".b-title-box .b-title") or wrap.select_one(".b-title"))
    info = wrap.select(".b-info li")
    writer = _text(info[0]) if info and "b-date" not in (info[0].get("class") or []) else ""
    date_s = _text(wrap.select_one(".b-info .b-date") or wrap.select_one(".b-date"))
    content = wrap.select_one(".b-content-box") or wrap.select_one(".b-con-box")
    if content is None:
        raise ValueError("본문 영역(b-content-box)을 찾지 못함")
    for junk in content.select(".b-file-box, .b-pager-box, .b-btn-wrap"):
        junk.decompose()
    lines = []
    for line in _block_lines(content):
        if BODY_STOP.match(line):
            break
        if not TITLE_LINE.match(line):
            lines.append(line)
    return {"title": title, "writer": writer, "date": date_s.replace(".", "-"),
            "lines": drop_english_translation(lines)}


def extract_attachments(html: str, page_url: str) -> list[Attachment]:
    """상세 페이지의 첨부 링크 목록 (요청하지 않는다)."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.select(".b-file-box a[href]"):
        name = _text(a.select_one("span") or a)
        if not name:
            continue
        out.append(Attachment(name=name, url=urljoin(page_url, a["href"]),
                              kind=attachment_kind(name)))
    return out


# ---------- 출처 ----------

class SejongBoardSource:
    source_type = SOURCE_TYPE

    def __init__(self, client: PoliteClient, attachments: AttachmentProcessor | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.client = client
        self.attachments = attachments or AttachmentProcessor(client, enabled=False)
        self._now = now

    def list_notices(self, *, since: date | None = None,
                     max_pages: int | None = None) -> Iterator[NoticeRef]:
        """최신 글부터. 공지 고정글은 매 페이지 반복되므로 한 번만 낸다.

        `since`보다 오래된 일반글이 나온 페이지에서 멈춘다 (게시판은 최신순).
        """
        seen: set[str] = set()
        offset, pages, last_offset = 0, 0, None
        while max_pages is None or pages < max_pages:
            if last_offset is not None and offset > last_offset:
                return
            html = self.client.get(LIST_URL.format(offset=offset)).text
            pages += 1
            refs = parse_list(html)
            if not any(not r.pinned for r in refs):
                return
            last_offset = parse_last_offset(html) if last_offset is None else last_offset
            reached_since = False
            for r in refs:
                if since is not None and r.posted_at is not None and r.posted_at < since:
                    reached_since = reached_since or not r.pinned
                    continue
                if r.source_id not in seen:
                    seen.add(r.source_id)
                    yield r
            if reached_since:
                return
            offset += PAGE_SIZE

    def fetch_notice(self, ref: NoticeRef) -> RawNotice:
        html = self.client.get(ref.url).text
        view = extract_view(html)
        title = view["title"] or ref.title
        atts = self.attachments.process(extract_attachments(html, ref.url),
                                        classify_notice_type(title))
        return RawNotice(
            source_type=SOURCE_TYPE, source_id=ref.source_id, url=ref.url, title=title,
            department=view["writer"] or ref.department,
            posted_at=_parse_date(view["date"]) or ref.posted_at,
            body_text="\n".join(view["lines"]), attachments=atts, fetched_at=self._now(),
        )
