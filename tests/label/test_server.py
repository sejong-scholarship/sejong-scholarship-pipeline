"""라벨링 도구 서버: 실제 서버를 임의 포트로 띄워 urllib로 호출한다 (127.0.0.1만)."""

import json
import os
import threading
import urllib.error
import urllib.request

import pytest
from labelsamples import GRADE, SOURCE_TEXT, base, complete_label, ev

from sejong_pipeline.label import server as srv
from sejong_pipeline.label.__main__ import main as label_main

TXT = SOURCE_TEXT


@pytest.fixture
def env(tmp_path):
    gold = tmp_path / "goldset"
    (gold / "sejong_board").mkdir(parents=True)
    (gold / "sejong_board" / "894852.txt").write_text(TXT, encoding="utf-8")
    (gold / "kosaf_csv").mkdir()
    (gold / "kosaf_csv" / "7.txt").write_text("상품명: 테스트장학\n", encoding="utf-8")
    (gold / "manifest.csv").write_text(
        "source,source_id,title,url_or_row,posted,category_guess,reason\n"
        "sejong_board,894852,성적향상장학금,u,2026-10-12,internal,r\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("비밀", encoding="utf-8")
    out = tmp_path / "out"
    app = srv.LabelApp(gold, out, "테스터")
    httpd = srv.make_server(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield type("Env", (), {"base": f"http://127.0.0.1:{httpd.server_address[1]}", "app": app,
                           "gold": gold, "out": out, "httpd": httpd, "tmp": tmp_path})
    httpd.shutdown()
    httpd.server_close()


def call(env, path, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(env.base + path, data=data, method=method,
                                 headers=hdrs | (headers or {}))
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read().decode("utf-8")) \
                if "json" in r.headers["Content-Type"] else r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_binds_loopback_only(env):
    assert env.httpd.server_address[0] == "127.0.0.1"


def test_static_pages_and_config(env):
    status, html = call(env, "/")
    assert status == 200 and "<html" in html
    assert call(env, "/app.js")[0] == 200
    assert call(env, "/api/config")[1] == {"labeler": "테스터", "out": str(env.out), "total": 2}


def test_list_and_notice_text(env):
    rows = call(env, "/api/notices")[1]
    by_id = {r["source_id"]: r for r in rows}
    assert by_id["894852"]["title"] == "성적향상장학금" and by_id["894852"]["status"] == "not_started"
    assert by_id["7"]["title"] == "상품명: 테스트장학"  # manifest에 없으면 첫 줄
    status, notice = call(env, "/api/notice/sejong_board/894852")
    assert status == 200 and notice["text"] == TXT and notice["label"] is None


def test_departments_endpoint(env):
    deps = call(env, "/api/departments")[1]
    assert deps and {"code", "name", "aliases"} <= set(deps[0])


def test_save_complete_label_writes_file_and_updates_status(env):
    status, res = call(env, "/api/label/sejong_board/894852", "PUT", complete_label())
    assert status == 200 and res == {"ok": True, "status": "complete", "missing": []}
    saved = json.loads((env.out / "sejong_board" / "894852.json").read_text(encoding="utf-8"))
    assert saved["conditions"][0]["evidence"]["quote"] == "2학년 이상 재학중인 자"
    assert call(env, "/api/notice/sejong_board/894852")[1]["label"] == saved
    statuses = {r["source_id"]: r["status"] for r in call(env, "/api/notices")[1]}
    assert statuses["894852"] == "complete"
    assert not list(env.gold.rglob("*.json"))  # 원문 폴더에는 아무것도 쓰지 않았다
    assert (env.gold / "sejong_board" / "894852.txt").read_text(encoding="utf-8") == TXT


def test_incomplete_and_excluded_statuses(env):
    call(env, "/api/label/sejong_board/894852", "PUT", base(conditions=[GRADE], none=[]))
    notice = call(env, "/api/notice/sejong_board/894852")[1]
    assert notice["status"] == "incomplete" and "department" in notice["missing"]
    call(env, "/api/label/kosaf_csv/7", "PUT", base("result", sid="7", stype="kosaf_csv"))
    assert call(env, "/api/notice/kosaf_csv/7")[1]["status"] == "excluded"


def test_whitespace_normalized_quote_is_accepted(env):
    doc = complete_label()
    doc["conditions"][0]["evidence"]["quote"] = "2학년   이상\n재학중인 자"
    assert call(env, "/api/label/sejong_board/894852", "PUT", doc)[0] == 200


def test_quote_not_in_source_is_rejected_with_path(env):
    doc = complete_label()
    doc["conditions"][1]["evidence"] = ev("원문에 없는 구절")
    status, res = call(env, "/api/label/sejong_board/894852", "PUT", doc)
    assert status == 422
    assert res["errors"][0]["path"] == "$.conditions[1].evidence.quote"
    assert not (env.out / "sejong_board" / "894852.json").exists()


def test_schema_unknown_department_and_none_conflict_rejected(env):
    bad = base(conditions=[{"type": "gpa", "min": 9, "scale": 4.5, "term": "prev",
                            "evidence": ev("평점 3.5점")}], none=[])
    status, res = call(env, "/api/label/sejong_board/894852", "PUT", bad)
    assert status == 422 and any("conditions[0]" in e["path"] for e in res["errors"])
    dept = base(conditions=[{"type": "department", "include": ["nope"], "evidence": ev("2학년")}],
                none=[])
    assert call(env, "/api/label/sejong_board/894852", "PUT", dept)[0] == 422
    conflict = base(conditions=[GRADE], none=["grade"])
    status, res = call(env, "/api/label/sejong_board/894852", "PUT", conflict)
    assert status == 422 and "none" in res["errors"][0]["path"]


def test_source_in_body_must_match_path(env):
    status, _ = call(env, "/api/label/sejong_board/894852", "PUT", complete_label(sid="1"))
    assert status == 422


def test_path_traversal_and_unknown_ids_rejected(env):
    for path in ("/api/notice/sejong_board/..%2F..%2Fsecret", "/api/notice/..%2F/secret",
                 "/api/notice/sejong_board/999", "/api/notice/sejong_board/894852/extra",
                 "/api/notice/../../secret.txt", "/%2e%2e/secret.txt"):
        assert call(env, path)[0] == 404, path
    for path in ("/api/label/sejong_board/..%2Fx", "/api/label/..%2Fout/894852"):
        assert call(env, path, "PUT", complete_label())[0] == 404, path
    assert not list(env.tmp.glob("*.json")) and not (env.tmp / "x.json").exists()


def test_foreign_host_header_rejected(env):
    status, _ = call(env, "/api/notices", headers={"Host": "evil.example"})
    assert status == 403


def test_put_requires_json_content_type_and_valid_json(env):
    req = urllib.request.Request(env.base + "/api/label/sejong_board/894852", data=b"{}",
                                 method="PUT", headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 415
    req = urllib.request.Request(env.base + "/api/label/sejong_board/894852", data=b"{x",
                                 method="PUT", headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 400


def test_failed_save_keeps_existing_label_and_leaves_no_temp(env, monkeypatch):
    first = complete_label(note="처음")
    call(env, "/api/label/sejong_board/894852", "PUT", first)
    target = env.out / "sejong_board" / "894852.json"
    before = target.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("디스크 오류")

    monkeypatch.setattr(os, "replace", boom)
    status, res = call(env, "/api/label/sejong_board/894852", "PUT", complete_label(note="둘째"))
    assert status == 500 and "저장 실패" in res["errors"][0]["message"]
    assert target.read_text(encoding="utf-8") == before
    assert [p.name for p in target.parent.iterdir()] == ["894852.json"]


def test_labeler_filled_from_server_option_when_missing(env):
    doc = complete_label()
    del doc["labeler"]
    assert call(env, "/api/label/sejong_board/894852", "PUT", doc)[0] == 200
    saved = json.loads((env.out / "sejong_board" / "894852.json").read_text(encoding="utf-8"))
    assert saved["labeler"] == "테스터"


def test_atomic_write_is_utf8_and_overwrites(tmp_path):
    path = tmp_path / "a" / "b.json"
    srv.atomic_write_json(path, {"이름": "한글"})
    srv.atomic_write_json(path, {"이름": "수정"})
    assert json.loads(path.read_bytes().decode("utf-8")) == {"이름": "수정"}
    assert "수정" in path.read_text(encoding="utf-8") and list(path.parent.iterdir()) == [path]


def test_cli_rejects_missing_goldset(tmp_path, capsys):
    assert label_main(["serve", "--goldset", str(tmp_path / "none"), "--no-browser"]) == 2


def test_condition_errors_name_the_offending_field(env):
    bad = base(conditions=[{"type": "gpa", "min": 3.5, "scale": 4.5, "term": "specific",
                            "evidence": ev("평점 3.5점")}], none=[])
    _, res = call(env, "/api/label/sejong_board/894852", "PUT", bad)
    messages = " ".join(e["message"] for e in res["errors"])
    assert "year" in messages and "any of the given schemas" not in messages
    assert res["errors"][0]["path"].startswith("$.conditions[0]")
    nested = base(conditions=[{"any_of": [[{"type": "income", "basis": "kosaf_bracket",
                                            "evidence": ev("8구간")}], [GRADE]],
                               "evidence": ev("또는")}], none=[])
    _, res = call(env, "/api/label/sejong_board/894852", "PUT", nested)
    assert any("any_of[0][0]" in e["path"] and "max" in e["message"] for e in res["errors"])
