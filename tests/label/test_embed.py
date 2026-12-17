"""라벨링 도구 관리자 페이지 내장: 상대 경로, 시범(pilot) 이름별 격리, Host 허용 목록."""

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from labelsamples import GRADE, SOURCE_TEXT, base, complete_label

from sejong_pipeline.label import server as srv
from sejong_pipeline.label.__main__ import main as label_main

SB = ["100", "101", "102", "103", "104", "105", "106"]
KC = ["1", "2", "3", "4", "5", "6", "7"]


def _make_gold(tmp_path):
    gold = tmp_path / "eval" / "goldset"
    rows = ["source,source_id,title,url_or_row,posted,category_guess,reason"]
    for src, ids in (("sejong_board", SB), ("kosaf_csv", KC)):
        (gold / src).mkdir(parents=True)
        for i in ids:
            (gold / src / f"{i}.txt").write_text(SOURCE_TEXT, encoding="utf-8")
            rows.append(f"{src},{i},공고{i},u,2026-10-12,internal,r")
    (gold / "manifest.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return gold


def _serve(app):
    httpd = srv.make_server(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class Client:
    def __init__(self, httpd, host=None):
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        self.host = host

    def call(self, path, method="GET", body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        if self.host:
            hdrs["Host"] = self.host
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read().decode("utf-8")
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))


def q(name):
    return "?labeler=" + urllib.parse.quote(name)


def put_label(c, name, sid="100", stype="sejong_board", doc=None, base_hash="current"):
    path = f"/api/notice/{stype}/{sid}{q(name)}"
    if base_hash == "current":
        base_hash = c.call(path)[1]["label_hash"]
    label = doc or complete_label()
    label["source"] = {"type": stype, "source_id": sid}
    return c.call(f"/api/label/{stype}/{sid}{q(name)}", "PUT", {"base_hash": base_hash, "label": label})


@pytest.fixture
def pilot(tmp_path):
    gold = _make_gold(tmp_path)
    httpd = _serve(srv.LabelApp(gold, mode="pilot"))
    yield type("E", (), {"c": Client(httpd), "gold": gold, "root": tmp_path / "eval" / "goldset-pilot"})
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def final(tmp_path):
    gold = _make_gold(tmp_path)
    httpd = _serve(srv.LabelApp(gold))
    yield type("E", (), {"c": Client(httpd), "gold": gold})
    httpd.shutdown()
    httpd.server_close()


def test_static_page_uses_only_relative_paths(final):
    status, html = final.c.call("/")
    assert status == 200
    assert not re.search(r"""(src|href|action)\s*=\s*["']/""", html)
    js = final.c.call("/app.js")[1]
    assert not re.search(r"""["'`]/api/""", js)  # 절대 /api 경로 없음
    assert 'api("api/notices")' in js and 'src="app.js"' in html
    # 하위 경로 프록시 뒤 상대 URL이 풀리는 곳과 직접 접속 모두 같은 파일을 준다
    assert final.c.call("/index.html")[1] == html


def test_final_mode_matches_previous_behavior(final):
    cfg = final.c.call("/api/config")[1]
    assert cfg["mode"] == "final" and cfg["shared_out"] is True
    assert len(final.c.call("/api/notices")[1]) == 14  # 전체 목록
    status, res = put_label(final.c, "", "100")
    assert status == 200 and res["status"] == "complete"
    assert (final.gold / "sejong_board" / "100.json").exists()


def test_pilot_lists_only_first_five_per_source_in_manifest_order(pilot):
    rows = pilot.c.call("/api/notices" + q("A"))[1]
    got = [(r["source"], r["source_id"]) for r in rows]
    assert got == [("sejong_board", i) for i in SB[:5]] + [("kosaf_csv", i) for i in KC[:5]]
    assert pilot.c.call("/api/config")[1]["mode"] == "pilot"
    # 시범 대상 밖 공고는 열 수도 저장할 수도 없다
    assert pilot.c.call("/api/notice/sejong_board/105" + q("A"))[0] == 404
    assert put_label(pilot.c, "A", "105", base_hash=None)[0] == 404


def test_pilot_labels_are_isolated_per_labeler(pilot):
    status, _ = put_label(pilot.c, "A", "100")
    assert status == 200
    assert (pilot.root / "A" / "sejong_board" / "100.json").exists()
    a = {r["source_id"]: r["status"] for r in pilot.c.call("/api/notices" + q("A"))[1]}
    b = {r["source_id"]: r["status"] for r in pilot.c.call("/api/notices" + q("B"))[1]}
    assert a["100"] == "complete" and b["100"] == "not_started"
    got = pilot.c.call("/api/notice/sejong_board/100" + q("B"))[1]
    assert got["label"] is None and got["label_hash"] is None
    # B가 같은 공고를 저장해도 A의 라벨은 그대로 (base_hash=null이 충돌 아님)
    assert put_label(pilot.c, "B", "100", doc=base(conditions=[GRADE], none=[]))[0] == 200
    a_label = pilot.c.call("/api/notice/sejong_board/100" + q("A"))[1]["label"]
    assert a_label["labeler"] == "테스터" and len(a_label["conditions"]) == 4
    assert not (pilot.gold / "sejong_board" / "100.json").exists()  # 공용 폴더에는 쓰지 않음


def test_pilot_requires_valid_name(pilot):
    assert pilot.c.call("/api/notices")[0] == 400
    for bad in ["..", "a/b", "a\\b", "../x", "x" * 21, "a b", "a.b", "%2e%2e", "a\nb", "이름!"]:
        assert pilot.c.call("/api/notices" + q(bad))[0] == 400, bad
        assert put_label(pilot.c, bad, base_hash=None)[0] == 400, bad
    for ok in ["A", "박서현", "kyu-2_x", "가" * 20]:
        assert pilot.c.call("/api/notices" + q(ok))[0] == 200, ok
    assert not pilot.root.exists() or list(pilot.root.iterdir()) == []  # 거부 때 폴더가 생기지 않음


def test_pilot_409_still_applies(pilot):
    path = "/api/notice/sejong_board/100" + q("A")
    stale = pilot.c.call(path)[1]["label_hash"]
    assert put_label(pilot.c, "A", base_hash=stale)[0] == 200
    status, body = put_label(pilot.c, "A", base_hash=stale)
    assert status == 409 and body["error"] == "conflict"


def test_final_409_still_applies(final):
    assert put_label(final.c, "", base_hash=None)[0] == 200
    assert put_label(final.c, "", base_hash=None)[0] == 409


def test_out_option_has_priority_over_mode(tmp_path):
    gold = _make_gold(tmp_path)
    out = tmp_path / "custom"
    httpd = _serve(srv.LabelApp(gold, out, "고정", mode="pilot"))
    try:
        c = Client(httpd)
        assert put_label(c, "누군가", base_hash=None)[0] == 200
        assert (out / "sejong_board" / "100.json").exists()
        assert c.call("/api/config")[1]["labeler"] == "고정"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_pilot_ids_override_and_unknown_rejected(tmp_path, capsys):
    gold = _make_gold(tmp_path)
    app = srv.LabelApp(gold, mode="pilot", pilot_ids=[("kosaf_csv", "7")])
    assert list(app.notices) == [("kosaf_csv", "7")]
    with pytest.raises(ValueError):
        srv.LabelApp(gold, mode="pilot", pilot_ids=[("kosaf_csv", "999")])
    assert label_main(["serve", "--goldset", str(gold), "--mode", "pilot",
                       "--pilot-ids", "kosaf_csv/999", "--no-browser"]) == 2


def test_host_check_default_and_allowed_host(tmp_path):
    gold = _make_gold(tmp_path)
    httpd = _serve(srv.LabelApp(gold, allowed_hosts=["labeler.example.com"]))
    try:
        assert Client(httpd, "127.0.0.1:8765").call("/api/config")[0] == 200  # 프록시가 바꿔 보내는 Host
        assert Client(httpd, "localhost:5173").call("/api/config")[0] == 200
        assert Client(httpd, "labeler.example.com").call("/api/config")[0] == 200
        assert Client(httpd, "labeler.example.com:443").call("/api/config")[0] == 200
        assert Client(httpd, "evil.example.com").call("/api/config")[0] == 403
        assert Client(httpd, "evil.example.com").call("/")[0] == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_allowed_host_default_is_loopback_only(final):
    final.c.host = "labeler.example.com"
    assert final.c.call("/api/config")[0] == 403
