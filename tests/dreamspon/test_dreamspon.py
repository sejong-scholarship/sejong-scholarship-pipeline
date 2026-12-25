"""드림스폰 후보 수집: 파싱, 스위치, 파일 전용 (네트워크 없음, HTML은 구조만 본뜬 가짜)."""

import json

import httpx
import pytest

from sejong_pipeline.collect import CollectOptions, run_collection
from sejong_pipeline.collect.__main__ import main
from sejong_pipeline.http_client import PoliteClient
from sejong_pipeline.sources.dreamspon import ENABLED_ENV, HOST, parse_detail, parse_list

ROBOTS = "User-agent: *\nAllow: /\nDisallow: /admin/\n"


def row(idx, title, org="가짜재단", state="모집중", tag="#장학금"):
    return (f'<tr><td class="td_subject"><p class="title"><a href="/scholarship/view.html?idx={idx}">'
            f'{title}</a></p><div class="hashtag"><span>{tag}</span></div></td><td>{org}</td><td class="td_day"><span class="count">D-6</span>'
            f'<span class="state">{state}</span></td><td class="hit">1</td></tr>')


def listing(*rows):
    return f'<div class="bo_table"><table><tbody>{"".join(rows)}</tbody></table></div>'


def detail(link="<a href=\"javascript:goScholarship('O', 'https://org.example/n?a=1', 1)\">공고</a>"):
    return ('<div class="infoTable"><ul><li class="col">원문공고</li><li>' + link + "</li></ul>"
            '<ul><li class="col">신청기간</li><li><p>2026. 11. 10. (화) ~ 2026. 12. 31. (목)</p></li>'
            '</ul></div><div class="memo">업체가 쓴 요약문</div>')


@pytest.fixture
def site(monkeypatch):
    monkeypatch.delenv(ENABLED_ENV, raising=False)
    seen = []
    pages = {"1": listing(row(1, "가 장학"), row(2, "마감 장학", state="마감")),
             "2": listing(row(1, "가 장학"), row(3, "나 장학"), row(6, "꿀팁", tag="#꿀팁")),
             "3": listing(row(4, "끝난 장학", state="마감")),
             "4": listing(row(5, "여기까지 오면 안 됨"))}

    def handler(req):
        seen.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if req.url.path == "/scholarship/list.html":
            return httpx.Response(200, text=pages[req.url.params.get("page", "1")])
        return httpx.Response(200, text=detail())

    client = PoliteClient(transport=httpx.MockTransport(handler), min_intervals={},
                          default_interval=0.0, allowed_hosts={HOST})
    return client, seen, pages


def test_off_by_default_sends_no_request(site, tmp_path):
    client, seen, _ = site
    r = run_collection("dreamspon", CollectOptions(client=client, data_dir=tmp_path))
    assert seen == [] and "꺼져 있다" in r.errors[0]["error"]


def test_collects_open_notices_metadata_only(site, tmp_path):
    client, seen, _ = site
    r = run_collection("dreamspon", CollectOptions(client=client, data_dir=tmp_path,
                                                   source_enabled=True))
    assert (r.listed, r.counts["new"], r.errors) == (2, 2, [])
    assert not any("page=4" in u for u in seen)
    text = (tmp_path / "dreamspon/1.json").read_text(encoding="utf-8")
    notice = json.loads(text)["notice"]
    assert notice["url"] == "https://org.example/n?a=1"
    assert "신청기간: 2026. 11. 10. (화) ~ 2026. 12. 31. (목)" in notice["body_text"]
    assert notice["hidden_reason"] == "candidate_only"
    assert "요약문" not in text
    assert not (tmp_path / "dreamspon/6.json").exists()
    again = run_collection("dreamspon", CollectOptions(client=client, data_dir=tmp_path,
                                                       source_enabled=True))
    assert again.counts["unchanged"] == 2


def test_untagged_scholarship_kept_promos_dropped():
    _, refs, skipped = parse_list(listing(
        row(1, "나라재단 일반장학", tag=""), row(2, "장학금 받는 꿀팁", tag=""),
        row(3, "장학재단 MOU", tag=""), row(4, "청년 이사비지원", tag="#청년")))
    assert [r.source_id for r in refs] == ["1"] and len(skipped) == 3


def test_missing_or_unsafe_original_link():
    assert parse_detail(detail(link=""))[1] is None
    assert parse_detail(detail(link="<a href=\"javascript:goScholarship('O', "
                                    "'javascript:x', 1)\">x</a>"))[1] is None


def test_changed_structure_warns(site, tmp_path):
    client, _, pages = site
    pages["1"] = "<html></html>"
    r = run_collection("dreamspon", CollectOptions(client=client, data_dir=tmp_path,
                                                   source_enabled=True))
    assert r.listed == 0 and "목록 0건" in r.warnings[0]


def test_db_store_refused(site, tmp_path):
    client, seen, _ = site
    r = run_collection("dreamspon", CollectOptions(client=client, data_dir=tmp_path,
                                                   source_enabled=True, store=object()))
    assert seen == [] and "파일로만" in r.errors[0]["error"]
    with pytest.raises(SystemExit):
        main(["dreamspon", "--store", "db"])
