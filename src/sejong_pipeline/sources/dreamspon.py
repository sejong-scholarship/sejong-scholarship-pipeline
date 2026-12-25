"""드림스폰 장학 목록 (`https://www.dreamspon.com/scholarship/list.html`) — 새 장학금 후보 찾기용.

드림스폰 글은 업체가 요약한 2차 자료라 자격요건의 근거가 될 수 없다. 그래서 요약 본문·이미지·첨부는
저장하지 않고 **제목·운영기관·신청기간·원문 공고 링크**만 남긴다. 관리자가 원문을 보고 수동 등록한다.

- 기본 꺼짐: `DREAMSPON_ENABLED=true`일 때만 요청한다 (collect.SourceSpec.enabled_env).
- 파일 저장만 한다. 파일을 DB로 옮겨도 `hidden_reason`이 있어 학생에게 보이지 않는다.
- '모집중' 글만. 모집중 글이 없는 페이지를 만나면 멈춘다 (상한 `MAX_PAGES`).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime

from bs4 import BeautifulSoup

from sejong_pipeline.http_client import PoliteClient
from sejong_pipeline.sources.base import NoticeRef, RawNotice, SourceError

SOURCE_TYPE = "dreamspon"
HOST = "www.dreamspon.com"
BASE_URL = f"https://{HOST}/scholarship/list.html"
VIEW_URL = f"https://{HOST}/scholarship/view.html?idx={{idx}}"
ENABLED_ENV = "DREAMSPON_ENABLED"
MIN_INTERVAL = 10.0
MAX_PAGES = 5
HIDDEN_REASON = "candidate_only"

_IDX = re.compile(r"/scholarship/view\.html\?idx=(\d+)")
_PROMO = re.compile(r"꿀팁|MOU")
_ORIGINAL = re.compile(r"goScholarship\(\s*'[^']*'\s*,\s*'(https?://[^']+)'")


def _text(node) -> str:
    return " ".join(node.get_text(" ").split()) if node else ""


def parse_list(html: str) -> tuple[int, list[NoticeRef], list[str]]:
    """(전체 행 수, '모집중' 장학금, '모집중'이지만 장학금이 아닌 것으로 보여 뺀 글 제목)."""
    rows, refs, skipped = 0, [], []
    for tr in BeautifulSoup(html, "html.parser").select(".bo_table tbody tr"):
        a = tr.select_one("p.title a[href]")
        m = _IDX.search(a["href"]) if a else None
        if m is None:
            continue
        rows += 1
        if _text(tr.select_one(".state")) != "모집중":
            continue
        tags = {_text(t) for t in tr.select(".hashtag span")}
        # 꿀팁·MOU 홍보 글과 대출·이사비 등을 뺀다. 태그가 빠진 진짜 장학금이 있어 제목도 본다
        if "#장학금" not in tags and (_PROMO.search(_text(a)) or "장학" not in _text(a)):
            skipped.append(_text(a))
            continue
        cells = tr.find_all("td", recursive=False)
        refs.append(NoticeRef(SOURCE_TYPE, m[1], VIEW_URL.format(idx=m[1]), _text(a),
                              _text(cells[1]) if len(cells) > 1 else "", None))
    return rows, refs, skipped


def parse_detail(html: str) -> tuple[str, str | None]:
    """(신청기간, 원문 공고 URL). 원문 링크가 없으면 None."""
    period, original = "", None
    for label in BeautifulSoup(html, "html.parser").select(".infoTable li.col"):
        value = label.find_next_sibling("li")
        if value is None:
            continue
        if _text(label) == "신청기간":
            period = _text(value)
        elif _text(label) == "원문공고":
            for a in value.select("a[href]"):
                if m := _ORIGINAL.search(a["href"]):
                    original = m[1]
                    break
    return period, original


class DreamsponSource:
    source_type = SOURCE_TYPE

    def __init__(self, client: PoliteClient):
        self.client = client
        self.notes: list[str] = []

    def list_notices(self, *, since: date | None = None,
                     max_pages: int | None = None) -> Iterator[NoticeRef]:
        """`since`는 쓰지 않는다 (목록에 게시일이 없다)."""
        seen: set[str] = set()
        for page in range(1, min(max_pages or MAX_PAGES, MAX_PAGES) + 1):
            url = BASE_URL if page == 1 else f"{BASE_URL}?page={page}"
            rows, refs, skipped = parse_list(self.client.get(url).text)
            if page == 1 and rows == 0:
                return  # run_collection이 "목록 0건 — 구조 변경" 경고를 낸다
            for title in skipped:
                note = f"장학금이 아닌 것으로 보여 뺀 글: {title}"
                if note not in self.notes:
                    self.notes.append(note)
            if not refs and not skipped:
                return
            for ref in refs:
                if ref.source_id not in seen:
                    seen.add(ref.source_id)
                    yield ref

    def fetch_notice(self, ref: NoticeRef) -> RawNotice:
        period, original = parse_detail(self.client.get(ref.url).text)
        if not period and original is None:
            raise SourceError("신청기간·원문공고를 찾지 못했다 — 상세 페이지 구조 확인")
        lines = [f"운영기관: {ref.department}", f"신청기간: {period or '미확인'}",
                 f"원문공고: {original or '없음'}", f"출처: 드림스폰 {ref.url}"]
        return RawNotice(
            source_type=SOURCE_TYPE, source_id=ref.source_id, url=original or ref.url,
            title=ref.title, department=ref.department, posted_at=None,
            body_text="\n".join(lines), fetched_at=datetime.now(UTC),
            notice_type="application", hidden_reason=HIDDEN_REASON)
