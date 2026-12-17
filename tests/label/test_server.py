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


def save(env, path, doc, base_hash="current"):
    """저장 헬퍼: 기본은 지금 파일의 해시를 base_hash로 보낸다 (충돌 없는 정상 저장)."""
    if base_hash == "current":
        got = call(env, path.replace("/api/label/", "/api/notice/"))
        base_hash = got[1].get("label_hash") if got[0] == 200 else None
    return call(env, path, "PUT", {"base_hash": base_hash, "label": doc})


def test_binds_loopback_only(env):
    assert env.httpd.server_address[0] == "127.0.0.1"


def test_static_pages_and_config(env):
    status, html = call(env, "/")
    assert status == 200 and "<html" in html
    assert call(env, "/app.js")[0] == 200
    assert call(env, "/api/config")[1] == {"labeler": "테스터", "out": str(env.out), "total": 2,
                                           "shared_out": False, "mode": "final"}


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
    status, res = save(env, "/api/label/sejong_board/894852", complete_label())
    assert status == 200 and res["ok"] and res["status"] == "complete" and res["missing"] == []
    assert res["hash"] == call(env, "/api/notice/sejong_board/894852")[1]["label_hash"]
    saved = json.loads((env.out / "sejong_board" / "894852.json").read_text(encoding="utf-8"))
    assert saved["conditions"][0]["evidence"]["quote"] == "2학년 이상 재학중인 자"
    assert call(env, "/api/notice/sejong_board/894852")[1]["label"] == saved
    statuses = {r["source_id"]: r["status"] for r in call(env, "/api/notices")[1]}
    assert statuses["894852"] == "complete"
    assert not list(env.gold.rglob("*.json"))  # 원문 폴더에는 아무것도 쓰지 않았다
    assert (env.gold / "sejong_board" / "894852.txt").read_text(encoding="utf-8") == TXT


def test_incomplete_and_excluded_statuses(env):
    save(env, "/api/label/sejong_board/894852", base(conditions=[GRADE], none=[]))
    notice = call(env, "/api/notice/sejong_board/894852")[1]
    assert notice["status"] == "incomplete" and "department" in notice["missing"]
    save(env, "/api/label/kosaf_csv/7", base("result", sid="7", stype="kosaf_csv"))
    assert call(env, "/api/notice/kosaf_csv/7")[1]["status"] == "excluded"


def test_whitespace_normalized_quote_is_accepted(env):
    doc = complete_label()
    doc["conditions"][0]["evidence"]["quote"] = "2학년   이상\n재학중인 자"
    assert save(env, "/api/label/sejong_board/894852", doc)[0] == 200


def test_quote_not_in_source_is_rejected_with_path(env):
    doc = complete_label()
    doc["conditions"][1]["evidence"] = ev("원문에 없는 구절")
    status, res = save(env, "/api/label/sejong_board/894852", doc)
    assert status == 422
    assert res["errors"][0]["path"] == "$.conditions[1].evidence.quote"
    assert not (env.out / "sejong_board" / "894852.json").exists()


def test_schema_unknown_department_and_none_conflict_rejected(env):
    bad = base(conditions=[{"type": "gpa", "min": 9, "scale": 4.5, "term": "prev",
                            "evidence": ev("평점 3.5점")}], none=[])
    status, res = save(env, "/api/label/sejong_board/894852", bad)
    assert status == 422 and any("conditions[0]" in e["path"] for e in res["errors"])
    dept = base(conditions=[{"type": "department", "include": ["nope"], "evidence": ev("2학년")}],
                none=[])
    assert save(env, "/api/label/sejong_board/894852", dept)[0] == 422
    conflict = base(conditions=[GRADE], none=["grade"])
    status, res = save(env, "/api/label/sejong_board/894852", conflict)
    assert status == 422 and "none" in res["errors"][0]["path"]


def test_source_in_body_must_match_path(env):
    status, _ = save(env, "/api/label/sejong_board/894852", complete_label(sid="1"))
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
    save(env, "/api/label/sejong_board/894852", first)
    target = env.out / "sejong_board" / "894852.json"
    before = target.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("디스크 오류")

    monkeypatch.setattr(os, "replace", boom)
    status, res = save(env, "/api/label/sejong_board/894852", complete_label(note="둘째"))
    assert status == 500 and "저장 실패" in res["errors"][0]["message"]
    assert target.read_text(encoding="utf-8") == before
    assert [p.name for p in target.parent.iterdir()] == ["894852.json"]


def test_labeler_filled_from_server_option_when_missing(env):
    doc = complete_label()
    del doc["labeler"]
    assert save(env, "/api/label/sejong_board/894852", doc)[0] == 200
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
    _, res = save(env, "/api/label/sejong_board/894852", bad)
    messages = " ".join(e["message"] for e in res["errors"])
    assert "year" in messages and "any of the given schemas" not in messages
    assert res["errors"][0]["path"].startswith("$.conditions[0]")
    nested = base(conditions=[{"any_of": [[{"type": "income", "basis": "kosaf_bracket",
                                            "evidence": ev("8구간")}], [GRADE]],
                               "evidence": ev("또는")}], none=[])
    _, res = save(env, "/api/label/sejong_board/894852", nested)
    assert any("any_of[0][0]" in e["path"] and "max" in e["message"] for e in res["errors"])


# --- PR #10 리뷰: 덮어쓰기 방지(409), 레거시 라벨 읽기 전용, 공용 폴더 표시 ---

P = "/api/label/sejong_board/894852"
N = "/api/notice/sejong_board/894852"


def test_get_returns_null_hash_without_file_and_hash_with_file(env):
    assert call(env, N)[1]["label_hash"] is None
    save(env, P, complete_label())
    h = call(env, N)[1]["label_hash"]
    import hashlib
    assert h == hashlib.sha256((env.out / "sejong_board" / "894852.json").read_bytes()).hexdigest()


def test_put_requires_base_hash(env):
    status, res = call(env, P, "PUT", {"label": complete_label()})
    assert status == 400 and "base_hash" in json.dumps(res, ensure_ascii=False)
    assert call(env, P, "PUT", complete_label())[0] == 400  # 옛 형식(라벨만)
    assert not (env.out / "sejong_board" / "894852.json").exists()


def test_two_tabs_second_save_gets_409_and_file_is_kept(env):
    h0 = call(env, N)[1]["label_hash"]  # 두 탭 모두 같은 시점에 연다 (파일 없음)
    a = call(env, P, "PUT", {"base_hash": h0, "label": complete_label(note="탭A")})
    assert a[0] == 200
    b = call(env, P, "PUT", {"base_hash": h0, "label": complete_label(note="탭B")})
    assert b[0] == 409 and b[1]["error"] == "conflict"
    saved = json.loads((env.out / "sejong_board" / "894852.json").read_text(encoding="utf-8"))
    assert saved["note"] == "탭A"
    # 새로 불러온 해시로는 저장된다
    h1 = call(env, N)[1]["label_hash"]
    assert call(env, P, "PUT", {"base_hash": h1, "label": complete_label(note="탭B")})[0] == 200
    # 응답의 hash를 이어 쓸 수 있다
    r = call(env, P, "PUT", {"base_hash": a[1]["hash"], "label": complete_label()})
    assert r[0] == 409


def test_null_base_hash_conflicts_when_file_exists_and_stale_hash_when_missing(env):
    save(env, P, complete_label())
    assert call(env, P, "PUT", {"base_hash": None, "label": complete_label()})[0] == 409
    (env.out / "sejong_board" / "894852.json").unlink()
    assert call(env, P, "PUT", {"base_hash": "0" * 64, "label": complete_label()})[0] == 409


def test_legacy_full_schema_label_is_read_only(env):
    legacy = {"source": {"type": "sejong_board", "source_id": "894852"}, "notice_type": "application",
              "conditions": [], "schedule": [], "summary": "다른 필드"}
    path = env.out / "sejong_board" / "894852.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    notice = call(env, N)[1]
    assert notice["readonly"] == "legacy" and notice["label"] == legacy
    before = path.read_bytes()
    status, _ = save(env, P, complete_label())
    assert status == 403 and path.read_bytes() == before
    assert call(env, "/api/notice/kosaf_csv/7")[1]["readonly"] is None


def test_unreadable_existing_file_is_read_only_too(env):
    path = env.out / "sejong_board" / "894852.json"
    path.parent.mkdir(parents=True)
    path.write_text("{깨짐", encoding="utf-8")
    assert call(env, N)[1]["readonly"] == "unreadable"
    assert save(env, P, complete_label())[0] == 403
    assert path.read_text(encoding="utf-8") == "{깨짐"


def test_shared_out_flag_when_out_equals_goldset(env):
    app = srv.LabelApp(env.gold, env.gold)
    assert app.shared_out is True
    assert srv.LabelApp(env.gold, env.out).shared_out is False


def test_cli_prints_shared_folder_warning(env, monkeypatch, capsys):
    class Stop(Exception):
        pass

    def boom(*a, **k):
        raise Stop

    monkeypatch.setattr("sejong_pipeline.label.__main__.make_server", boom)
    with pytest.raises(Stop):
        label_main(["serve", "--goldset", str(env.gold), "--no-browser"])
    assert "공용 폴더에 저장 중" in capsys.readouterr().out
    with pytest.raises(Stop):
        label_main(["serve", "--goldset", str(env.gold), "--out", str(env.out), "--no-browser"])
    assert "공용 폴더에 저장 중" not in capsys.readouterr().out


def test_grade_overrides_roundtrip_schema_example(env):
    """스키마 §5-2 예: "3학년 1학기 진학예정 (5년제는 4학년 1학기 진급예정)" + 이수학기 예외."""
    grade = {"type": "grade_level", "values": [3], "basis": "next_term",
             "overrides": {"five_year": {"values": [4]}, "final_year": {"values": [4, 5]}},
             "evidence": ev("2학년 이상 재학중인 자")}
    sem = {"type": "completed_semesters", "min": 4, "overrides": {
        "five_year": {"min": 6, "max": 8}, "final_year": {"min": 7}},
        "evidence": ev("2학년 이상 재학중인 자")}
    doc = base(conditions=[grade, sem], none=["department", "grades", "income", "schedule"])
    status, res = save(env, P, doc)
    assert status == 200 and res["status"] == "complete"
    got = call(env, N)[1]["label"]
    assert got["conditions"][0]["overrides"] == {"five_year": {"values": [4]},
                                                 "final_year": {"values": [4, 5]}}
    assert got["conditions"][1]["overrides"]["five_year"] == {"min": 6, "max": 8}
    bad = {**grade, "overrides": {"five_year": {"values": []}}}
    assert save(env, P, base(conditions=[bad], none=[]))[0] == 422
