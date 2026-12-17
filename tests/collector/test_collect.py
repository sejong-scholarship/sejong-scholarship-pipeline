"""수집 실행(run_collection)과 CLI. 가짜 사이트 + 임시 폴더, 네트워크 없음."""

import json
from datetime import date

import pytest
from conftest import fixture_text, make_list_html, make_pdf

from sejong_pipeline import collect
from sejong_pipeline.collect import CollectOptions, run_collection
from sejong_pipeline.collect import __main__ as cli

ROWS = [
    ("810632", "2019-2학기 특기장학금 신청안내", "2026.12.01", True, True),  # 공지 고정글
    ("896512", "2026-2 국가이공계 일시지원 장학생 선발 안내", "2026.11.20", False, True),
    ("894852", "2026-2 성적향상장학금 신청안내", "2026.10.12", False, True),
    ("810931", "2025학년도 하이트진로 장학생 선발 안내", "2026.09.01", False, True),
]
PDF = make_pdf(["지원자격: 이공계열 3학년", "끝"])


@pytest.fixture
def site(fake_sejong):
    fake_sejong.list_html = {0: make_list_html(ROWS)}
    fake_sejong.downloads["238363"] = (PDF, "application/pdf")
    return fake_sejong


def _opts(site, tmp_path, **kw):
    return CollectOptions(data_dir=tmp_path, client=site.client(), **kw)


def test_first_run_saves_all_as_new(site, tmp_path, monkeypatch):
    monkeypatch.delenv("SEJONG_ATTACHMENTS_ENABLED", raising=False)
    events = []
    result = run_collection("sejong-board", _opts(site, tmp_path), progress=events.append)
    assert result.counts == {"new": 4, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    assert result.attachments_enabled is False
    assert result.errors == [] and not result.cancelled
    assert result.finished_at >= result.started_at
    saved = json.loads((tmp_path / "sejong_board/896512.json").read_text(encoding="utf-8"))
    assert saved["notice_type"] == "application"
    assert saved["notice"]["attachments"][0]["skipped_reason"] == "disabled"
    assert not any("mode=download" in p for p in site.paths())
    assert events[0].kind == "start" and "첨부파일 수집: 꺼짐" in events[0].message
    assert events[-1].kind == "finish"
    assert len(list((tmp_path / "runs").glob("*.json"))) == 1


def test_second_run_detects_unchanged_and_changed(site, tmp_path):
    run_collection("sejong-board", _opts(site, tmp_path))
    site.overrides["894852"] = fixture_text("view_894852.html").replace("제외됨", "제외하지 않음")
    result = run_collection("sejong-board", _opts(site, tmp_path))
    assert result.counts == {"new": 0, "changed": 1, "unchanged": 3, "skipped": 0, "failed": 0}
    saved = json.loads((tmp_path / "sejong_board/894852.json").read_text(encoding="utf-8"))
    assert saved["change"] == "changed" and len(saved["previous_hashes"]) == 1


def test_only_new_skips_known_without_requests(site, tmp_path):
    run_collection("sejong-board", _opts(site, tmp_path))
    site.requests.clear()
    result = run_collection("sejong-board", _opts(site, tmp_path, only_new=True))
    assert result.counts["skipped"] == 4
    assert not any("mode=view" in p for p in site.paths())


def test_dry_run_lists_only(site, tmp_path):
    events = []
    result = run_collection("sejong-board", _opts(site, tmp_path, dry_run=True),
                            progress=events.append)
    assert result.listed == 4 and sum(result.counts.values()) == 0
    assert not any("mode=view" in p for p in site.paths())
    assert not (tmp_path / "sejong_board").exists()
    assert sum(e.kind == "listed" for e in events) == 4


def test_since_filters(site, tmp_path):
    result = run_collection("sejong-board", _opts(site, tmp_path, since=date(2026, 10, 1)))
    assert result.listed == 3  # 2026-09-01 글 제외


def test_attachments_switch_option_and_env(site, tmp_path, monkeypatch):
    monkeypatch.setenv("SEJONG_ATTACHMENTS_ENABLED", "true")
    result = run_collection("sejong-board", _opts(site, tmp_path))
    assert result.attachments_enabled is True
    saved = json.loads((tmp_path / "sejong_board/896512.json").read_text(encoding="utf-8"))
    assert "이공계열 3학년" in saved["notice"]["attachments"][0]["text"]
    # 신청 공고의 PDF만: 810931의 docx는 unsupported, 894852의 hwp도 unsupported
    hwp = json.loads((tmp_path / "sejong_board/894852.json").read_text(encoding="utf-8"))
    assert hwp["notice"]["attachments"][0]["skipped_reason"] == "unsupported"
    # 옵션이 환경변수보다 우선
    result = run_collection("sejong-board",
                            _opts(site, tmp_path / "b", attachments_enabled=False))
    assert result.attachments_enabled is False


def test_disabling_attachments_later_keeps_text_and_unchanged(site, tmp_path):
    run_collection("sejong-board", _opts(site, tmp_path, attachments_enabled=True))
    result = run_collection("sejong-board", _opts(site, tmp_path, attachments_enabled=False))
    assert result.counts["unchanged"] == 4
    saved = json.loads((tmp_path / "sejong_board/896512.json").read_text(encoding="utf-8"))
    assert saved["notice"]["attachments"][0]["text"]


def test_failures_are_counted_and_run_continues(site, tmp_path):
    site.views.pop("894852")
    result = run_collection("sejong-board", _opts(site, tmp_path))
    assert result.counts["failed"] == 1 and result.counts["new"] == 3
    assert result.errors[0]["source_id"] == "894852"


def test_cancel_between_requests(site, tmp_path):
    calls = {"n": 0}

    def should_cancel():
        calls["n"] += 1
        return calls["n"] > 4

    result = run_collection("sejong-board", _opts(site, tmp_path, should_cancel=should_cancel))
    assert result.cancelled
    assert sum(result.counts.values()) < 4


def test_zero_rows_warns(fake_sejong, tmp_path):
    fake_sejong.list_html = {0: make_list_html([])}
    result = run_collection("sejong-board", CollectOptions(data_dir=tmp_path,
                                                           client=fake_sejong.client()))
    assert result.listed == 0
    assert any("0건" in w for w in result.warnings)


def test_unknown_source(tmp_path):
    with pytest.raises(ValueError):
        run_collection("nope", CollectOptions(data_dir=tmp_path))


def test_estimate_message():
    # robots.txt 1 + 목록 1 + 상세 최대 10 = 12건 × 10초
    assert "최대 약 2분" in collect.estimate_message(max_pages=1, interval=10.0)
    assert "페이지 수 미정" in collect.estimate_message(max_pages=None, interval=10.0)


def test_default_client_is_sejong_only_with_interval_and_request_log(tmp_path):
    client = collect.make_client(CollectOptions(data_dir=tmp_path))
    try:
        assert client.allowed_hosts == {"www.sejong.ac.kr"}
        assert client.interval_for("www.sejong.ac.kr") >= 10.0
        assert client.request_log == tmp_path / "requests.log"
    finally:
        client.close()


def test_cli_ctrl_c_cancels_cleanly(site, tmp_path, monkeypatch, capsys):
    """Ctrl+C(SIGINT) → 진행 중 요청 뒤 멈추고 지금까지 결과를 출력한다."""
    import signal

    original = site.handler

    def handler(req):
        if "mode=view" in str(req.url):
            signal.raise_signal(signal.SIGINT)
        return original(req)

    site.handler = handler
    monkeypatch.setattr(collect, "make_client", lambda options: site.client())
    code = cli.main(["sejong-board", "--max-pages", "1", "--data-dir", str(tmp_path),
                     "--env-file", str(tmp_path / "none.env")])
    out = capsys.readouterr().out
    assert code == 130
    assert "취소" in out and "new 1 · changed 0" in out
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_cli(site, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SEJONG_ATTACHMENTS_ENABLED", raising=False)
    monkeypatch.setattr(collect, "make_client", lambda options: site.client())
    code = cli.main(["sejong-board", "--since", "2019-01-01", "--max-pages", "1",
                     "--data-dir", str(tmp_path), "--env-file", str(tmp_path / "none.env")])
    out = capsys.readouterr().out
    assert code == 0
    assert "첨부파일 수집: 꺼짐" in out and "요청 간격" in out
    assert "new 4 · changed 0 · unchanged 0 · skipped 0 · failed 0" in out


def test_cli_attachments_flag_and_dry_run(site, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(collect, "make_client", lambda options: site.client())
    code = cli.main(["sejong-board", "--max-pages", "1", "--attachments", "--dry-run",
                     "--data-dir", str(tmp_path), "--env-file", str(tmp_path / "none.env")])
    out = capsys.readouterr().out
    assert code == 0
    assert "첨부파일 수집: 켜짐" in out and "896512" in out


def test_cli_reads_env_file(site, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SEJONG_ATTACHMENTS_ENABLED", raising=False)
    monkeypatch.setattr(collect, "make_client", lambda options: site.client())
    env = tmp_path / ".env"
    env.write_text("# 주석\nSEJONG_ATTACHMENTS_ENABLED=true\n", encoding="utf-8")
    cli.main(["sejong-board", "--max-pages", "1", "--dry-run", "--data-dir", str(tmp_path),
              "--env-file", str(env)])
    assert "첨부파일 수집: 켜짐" in capsys.readouterr().out
