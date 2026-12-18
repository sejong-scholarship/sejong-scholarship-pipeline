"""정답셋 원문 수집 스크립트(scripts/goldset)의 네트워크 없는 부분."""

import argparse
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parents[2] / "scripts/goldset"))

import fetch_sejong_board as board
import polite
import sample_kosaf_csv as kosaf

VIEW_HTML = """<html><body>
<div class="b-view-common-wrap">
  <div class="b-title-box"><p class="b-title">2026-2 성적향상장학금 신청 안내</p>
    <ul class="b-info"><li>학생지원과</li><li class="b-date"><span>2026.10.12</span></li>
    <li class="b-hit"><span>1234</span></li></ul></div>
  <div class="b-content-box">
    <p>1. 지원자격 : &lsquo;정규학기 이내&rsquo; 재학중인 자</p>
    <p>&nbsp;- 직전학기 성적 : 15학점(최종학년 10학점)이상<br>취득하고 평점 3.5점 이상인 자</p>
    <table><tr><th>구분</th><th>기간</th></tr>
      <tr><td>신청</td><td>10.19 ~ 11.6</td></tr></table>
    <p>2026-2 Academic improvement scholarship Application Notice</p>
    <p>■ Eligibility</p>
    <p>Eligibility: Undergraduate students enrolled within the regular semesters.</p>
    <p>Previous semester: at least 15 credits completed with a GPA of 3.5 or higher.</p>
    <p>Please submit the application form to the Student Support Team by November 6.</p>
    <p>■ Inquiries : 학생지원과 02-3408-3440</p>
    <script>alert(1)</script>
  </div>
  <div class="b-file-box"><a href="/_attach/x.hwp">신청서.hwp</a></div>
  <div class="b-pager-box"><p><a>Prev</a></p><p><a>이전 글 제목</a></p></div>
</div></body></html>"""


def test_extract_view_body_only():
    view = board.extract_view(VIEW_HTML)
    assert view["title"] == "2026-2 성적향상장학금 신청 안내"
    assert view["date"] == "2026-10-12"
    assert view["writer"] == "학생지원과"
    assert view["lines"] == [
        "1. 지원자격 : ‘정규학기 이내’ 재학중인 자",
        "- 직전학기 성적 : 15학점(최종학년 10학점)이상",
        "취득하고 평점 3.5점 이상인 자",
        "구분 | 기간",
        "신청 | 10.19 ~ 11.6",
    ]


def test_extract_view_requires_container():
    with pytest.raises(ValueError):
        board.extract_view("<html><body><p>없음</p></body></html>")


def test_drop_english_keeps_short_english_inside_korean():
    lines = ["신청 방법: 포털 접속", "URL: https://example.com/apply", "문의: 학생지원과"]
    assert board.drop_english_translation(lines) == lines


@pytest.mark.parametrize("title, kind", [
    ("2026-2 성적향상장학금 신청 안내", "application"),
    ("2027학년도 한국지도자육성장학재단 장학생 추천 안내", "application"),
    ("2026-2 학생회관복지장학금 장학생 선발결과 안내", "other"),
    ("2027-1학기 국가근로 장학생 신청 안내", "other"),
    ("2026-2 교내장학금 지급 안내", "other"),
    ("2026 푸른등대 삼성기부장학금 신규장학생 선발안내", "application"),
    ("2026-2 TOPIK Excellence Scholarship - Application Notice", "application"),
    ("2023-2 인문100년 일시지원 장학생 선발 안내(시간변경)", "application"),
    ("2020년 2학기 농촌출신대학생 학자금융자(무이자) 지원 안내", "other"),
])
def test_classify_title(title, kind):
    assert board.classify_title(title) == kind


def _row(**kw):
    base = {"번호": "1", "운영기관명": "가", "상품명": "나", "상품구분": "장학금",
            "대학구분": "4년제(5~6년제포함)", "학년구분": "대학2학기대학3학기",
            "추천필요여부 상세내용": "해당없음", "모집시작일": "2026-01-01"}
    return {**base, **kw}


def test_four_year_undergrad_filter():
    assert kosaf.is_four_year_undergrad(_row())
    assert not kosaf.is_four_year_undergrad(_row(대학구분="전문대(2~3년제)"))
    assert not kosaf.is_four_year_undergrad(_row(학년구분="박사과정석사2학기이상"))
    assert kosaf.eligible_rows([_row(), _row(상품구분="학자금")]) == [_row()]


def test_sample_is_deterministic():
    rows = [_row(번호=str(i)) for i in range(1, 101)]
    a = [r["번호"] for r in kosaf.sample_rows(rows, 10, 7)]
    assert a == [r["번호"] for r in kosaf.sample_rows(list(reversed(rows)), 10, 7)]
    assert len(set(a)) == 10


def test_sample_more_excludes_existing_and_is_deterministic():
    rows = [_row(번호=str(i)) for i in range(1, 101)]
    first = {r["번호"] for r in kosaf.sample_rows(rows, 10, 7)}
    more = [r["번호"] for r in kosaf.sample_more(rows, first, 10, 7)]
    assert len(set(more)) == 10 and not (set(more) & first)
    assert more == [r["번호"] for r in kosaf.sample_more(list(reversed(rows)), first, 10, 7)]


def test_row_to_text_and_category():
    text = kosaf.row_to_text(_row(상품명="줄\n바꿈"))
    assert "상품명: 줄 바꿈\n" in text
    assert kosaf.category_guess(_row()) == "external_direct"
    assert kosaf.category_guess(_row(**{"추천필요여부 상세내용": "○ 대학 총장 추천"})) \
        == "external_recommended"


def test_decode_csv_cp949():
    raw = "번호,상품명\n1 ,장학금\n".encode("cp949")
    assert kosaf.decode_csv(raw) == [{"번호": "1", "상품명": "장학금"}]


@pytest.mark.parametrize("url", ["https://www.sejong.ac.kr/_attach/file.pdf",
                                 "https://www.sejong.ac.kr/kor/intro/notice7.do?mode=download&x=1"])
def test_polite_refuses_attachments(tmp_path, url):
    with pytest.raises(ValueError):
        polite.PoliteFetcher(tmp_path / "log").get(url)
    assert not (tmp_path / "log").exists()


def test_polite_waits_after_logged_request(tmp_path, monkeypatch):
    log = tmp_path / "log"
    log.write_text(f"{time.time():.3f}\tts\t200\tGET x\n", encoding="utf-8")
    slept = []
    monkeypatch.setattr(polite.time, "sleep", slept.append)

    class Resp:
        status = 200

        def read(self):
            return b"ok"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(polite.urllib.request, "urlopen", lambda req, timeout: Resp())
    assert polite.PoliteFetcher(log).get("https://example.com/") == b"ok"
    assert slept and slept[0] > 10
    count, _ = polite.check_intervals(log)
    assert count == 2


def test_polite_uses_monotonic_within_process(tmp_path, monkeypatch):
    """벽시계가 뒤로 보정돼도 같은 프로세스의 연속 요청은 단조 시계로 간격을 지킨다."""
    slept = []
    monkeypatch.setattr(polite.time, "sleep", slept.append)
    monkeypatch.setattr(polite.urllib.request, "urlopen",
                        lambda req, timeout: (_ for _ in ()).throw(OSError("offline")))
    f = polite.PoliteFetcher(tmp_path / "log")
    with pytest.raises(OSError):
        f.get("https://example.com/a")
    (tmp_path / "log").write_text("0.000\tts\terror\tGET a\n", encoding="utf-8")  # 벽시계 기록 무력화
    with pytest.raises(OSError):
        f.get("https://example.com/b")
    assert slept and slept[0] > 10


def _holdout_env(tmp_path, monkeypatch, ids):
    cache = tmp_path / "cache"
    (cache / "view").mkdir(parents=True)
    for i in ids:
        (cache / "view" / f"{i}.html").write_text(VIEW_HTML, encoding="utf-8")
    goldset = tmp_path / "goldset"
    (goldset / "sejong_board").mkdir(parents=True)
    (goldset / "sejong_board" / "111.txt").write_text("x", encoding="utf-8")
    sel = tmp_path / "holdout_selection.csv"
    sel.write_text("article_no,category_guess,reason\n" + "".join(f"{i},internal,r\n" for i in ids),
                   encoding="utf-8")
    base_sel = tmp_path / "base_selection.csv"
    base_sel.write_text("article_no,category_guess,reason\n222,internal,r\n", encoding="utf-8")
    monkeypatch.setattr(board, "CACHE", cache)
    monkeypatch.setattr(board, "GOLDSET_DIR", goldset)
    monkeypatch.setattr(board, "SELECTION", base_sel)
    return sel


class _NoNet:
    def get(self, url):  # 캐시가 있으면 요청하지 않아야 한다
        raise AssertionError(f"요청하면 안 됨: {url}")


def test_holdout_fetch_writes_own_folder_and_manifest(tmp_path, monkeypatch):
    sel = _holdout_env(tmp_path, monkeypatch, ["901", "902"])
    out = tmp_path / "holdout"
    args = argparse.Namespace(selection=sel, out_dir=out, dry_run=False)
    assert board.cmd_fetch(args, _NoNet()) == 0
    assert sorted(p.name for p in (out / "sejong_board").glob("*.txt")) == ["901.txt", "902.txt"]
    manifest = (out / "manifest.csv").read_text(encoding="utf-8")
    assert "901" in manifest and "902" in manifest
    assert not (tmp_path / "goldset" / "manifest.csv").exists()  # 정답셋 manifest는 건드리지 않는다


@pytest.mark.parametrize("dup", ["111", "222"])
def test_holdout_rejects_goldset_overlap(tmp_path, monkeypatch, dup):
    sel = _holdout_env(tmp_path, monkeypatch, ["901", dup])
    args = argparse.Namespace(
        selection=sel, out_dir=tmp_path / "holdout", dry_run=False)
    assert board.cmd_fetch(args, _NoNet()) == 2
    assert not (tmp_path / "holdout").exists()


def test_holdout_dry_run_counts_uncached_without_requests(tmp_path, monkeypatch, capsys):
    sel = _holdout_env(tmp_path, monkeypatch, ["901"])
    with sel.open("a", encoding="utf-8") as f:
        f.write("903,internal,r\n")  # 캐시 없음
    args = argparse.Namespace(
        selection=sel, out_dir=tmp_path / "holdout", dry_run=True)
    assert board.cmd_fetch(args, _NoNet()) == 0
    assert "새로 요청 1건" in capsys.readouterr().out
    assert not (tmp_path / "holdout").exists()
