"""구조화 테스트 공용 헬퍼."""

import pathlib
from datetime import date

from sejong_pipeline.structuring.types import Notice

ROOT = pathlib.Path(__file__).parents[2]
GOLDSET = ROOT / "eval/goldset"


def goldset_notice(source_dir: str, source_id: str) -> Notice:
    text = (GOLDSET / source_dir / f"{source_id}.txt").read_text(encoding="utf-8")
    title = text.splitlines()[0]
    source = "sejong_board" if source_dir == "sejong_board" else "kosaf_api"
    return Notice(id=source_id, source=source, source_id=source_id, title=title,
                  body_text=text, posted_on=date(2026, 9, 10))


def sample_notice(nid="n1", **kw) -> Notice:
    base = {
        "id": nid, "source": "sejong_board", "source_id": "900001",
        "title": "2027-1 테스트장학금 신청안내",
        "body_text": ("2027학년도 1학기 테스트장학금 신청을 받습니다.\n"
                   "■ 자격요건\n① 2학년 재학생으로 직전학기 평점 3.5점 이상인 자\n"
                   "② 징계사실이 없는 자\n"
                   "■ 장학금액 : 50만원\n"
                   "■ 신청기간 : 2027년 2월 1일(월) ~ 2월 10일(수) 오후4시까지\n"),
        "posted_on": date(2027, 1, 20), "url": "https://example.com/n/900001",
        "organization": "학생지원과"}
    base.update(kw)
    return Notice(**base)
