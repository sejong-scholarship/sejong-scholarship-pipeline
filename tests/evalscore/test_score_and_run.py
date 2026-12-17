"""eval score / eval run (가짜 라벨·예측, LLM_MOCK). 정답셋 라벨은 아직 없다."""

import copy
import json
import pathlib

import pytest

from sejong_pipeline.eval import __main__ as cli
from sejong_pipeline.eval import score as sc
from sejong_pipeline.schema.validate import validate

ROOT = pathlib.Path(__file__).parents[2]
GOLD = ROOT / "eval/goldset"
EXAMPLE = json.loads((ROOT / "examples/records/merit-improvement-2026-2.json").read_text("utf-8"))
STEM = json.loads((ROOT / "examples/records/stem-temporary-2026-2.json").read_text("utf-8"))


def put(folder: pathlib.Path, sid: str, doc: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    d = copy.deepcopy(doc)
    d["source"] = {**d["source"], "source_id": sid}
    (folder / f"{sid}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def test_identical_prediction_scores_100(tmp_path):
    put(tmp_path / "lab", "1", EXAMPLE)
    put(tmp_path / "lab", "2", STEM)
    put(tmp_path / "pred", "1", EXAMPLE)
    put(tmp_path / "pred", "2", STEM)
    r = sc.score(tmp_path / "lab", tmp_path / "pred")
    assert r.labels == 2 and r.scored == 2 and r.mean == 1.0
    assert all(r.accuracy(f) == 1.0 for f in sc.FIELDS)
    assert "평균" in sc.format_report(r)


def test_each_field_is_scored_separately(tmp_path):
    put(tmp_path / "lab", "1", EXAMPLE)
    pred = copy.deepcopy(EXAMPLE)
    gpa = next(c for c in pred["conditions"] if c["type"] == "gpa")
    gpa["min"] = 2.0  # 성적만 틀림
    put(tmp_path / "pred", "1", pred)
    r = sc.score(tmp_path / "lab", tmp_path / "pred")
    assert r.accuracy("성적") == 0 and r.accuracy("학년") == 1 and r.accuracy("신청기간") == 1
    assert r.accuracy("소득분위") == 1 and r.accuracy("학과") == 1
    assert r.mean == pytest.approx(0.8)
    case = r.wrong["성적"][0]
    assert case.source_id == "1" and case.label != case.pred
    assert "정답:" in sc.format_report(r)


def test_grade_department_income_and_period(tmp_path):
    lab = copy.deepcopy(STEM)
    lab["conditions"].append({"type": "income", "basis": "kosaf_bracket", "max": 8,
                              "evidence": {"quote": "x"}})
    put(tmp_path / "lab", "1", lab)
    pred = copy.deepcopy(lab)
    pred["conditions"] = [c for c in pred["conditions"] if c.get("type") != "grade_level"]
    for c in pred["conditions"]:
        if c.get("type") == "income":
            c["max"] = 9
        if c.get("type") == "department":
            c["fields"] = ["natural"]
    pred["schedule"][0]["end"] = "2030-01-01"
    put(tmp_path / "pred", "1", pred)
    r = sc.score(tmp_path / "lab", tmp_path / "pred")
    for f in ("학년", "학과", "소득분위", "신청기간"):
        assert r.accuracy(f) == 0, f
    assert r.accuracy("성적") == 1  # any_of 구조까지 같음


def test_period_compares_dates_not_times(tmp_path):
    put(tmp_path / "lab", "1", EXAMPLE)
    pred = copy.deepcopy(EXAMPLE)
    pred["schedule"][0]["end"] = EXAMPLE["schedule"][0]["end"][:10] + "T09:00:00+09:00"
    put(tmp_path / "pred", "1", pred)
    assert sc.score(tmp_path / "lab", tmp_path / "pred").accuracy("신청기간") == 1


def test_missing_prediction_counts_wrong(tmp_path):
    put(tmp_path / "lab", "1", EXAMPLE)
    put(tmp_path / "lab", "2", EXAMPLE)
    put(tmp_path / "pred", "1", EXAMPLE)
    put(tmp_path / "pred", "9", EXAMPLE)
    r = sc.score(tmp_path / "lab", tmp_path / "pred")
    assert r.missing_pred == ["2"] and r.extra_pred == ["9"]
    assert r.accuracy("성적") == 0.5


def test_unparsed_ratio_and_quote_failure_rate(tmp_path):
    put(tmp_path / "lab", "1", EXAMPLE)
    pred = copy.deepcopy(EXAMPLE)
    pred["unparsed"] = [{"text": "토익", "evidence": None}]
    put(tmp_path / "pred", "1", pred)
    (tmp_path / "pred" / "_run.json").write_text(json.dumps(
        {"quotes_total": 20, "quotes_failed": 3}), encoding="utf-8")
    r = sc.score(tmp_path / "lab", tmp_path / "pred")
    assert r.unparsed_notices == 1 and r.unparsed_items == 1
    assert (r.quotes_total, r.quotes_failed) == (20, 3)
    text = sc.format_report(r)
    assert "15.0%" in text and "100.0%" in text


def test_quote_failure_without_run_file_uses_source_txt(tmp_path):
    lab = tmp_path / "lab"
    put(lab, "1", EXAMPLE)
    (lab / "1.txt").write_text("원문에는 이 문장만 있다", encoding="utf-8")
    put(tmp_path / "pred", "1", EXAMPLE)
    r = sc.score(lab, tmp_path / "pred")
    assert r.quotes_total > 0 and r.quotes_failed == r.quotes_total


def test_score_cli(tmp_path, capsys):
    put(tmp_path / "lab", "1", EXAMPLE)
    put(tmp_path / "pred", "1", EXAMPLE)
    assert cli.main(["score", "--labels", str(tmp_path / "lab"), "--pred",
                     str(tmp_path / "pred")]) == 0
    assert "필드별 정확도" in capsys.readouterr().out
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["score", "--labels", str(empty), "--pred", str(tmp_path / "pred")]) == 2


# --- eval run (LLM_MOCK) ---

def run_args(tmp_path, *extra):
    return ["run", "--goldset", str(GOLD), "--out", str(tmp_path / "out"),
            "--data-dir", str(tmp_path / "data"), "--env-file", str(tmp_path / "none"), *extra]


def test_run_dry_run_and_gates(tmp_path, capsys):
    assert cli.main(run_args(tmp_path, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "대상 50건" in out and "예상 비용" in out
    assert not (tmp_path / "out").exists()
    assert cli.main(run_args(tmp_path)) == 1  # --yes 없음
    assert not (tmp_path / "out").exists()


def test_run_with_mock_then_score_against_fake_labels(tmp_path, capsys, monkeypatch):
    assert cli.main(run_args(tmp_path, "--yes", "--limit", "6")) == 0
    out = tmp_path / "out"
    preds = sorted(p for p in out.glob("*.json") if not p.name.startswith("_"))
    assert len(preds) == 6
    for p in preds:
        assert validate("eligibility", json.loads(p.read_text("utf-8"))) == []
    run_info = json.loads((out / "_run.json").read_text("utf-8"))
    assert run_info["mock"] is True and run_info["cost_usd"] == 0
    assert (tmp_path / "data/llm-usage.jsonl").exists()
    # 가짜 라벨 = 예측 그대로 복사 (원문 .txt도 옆에) → 100%, quote 실패율 0
    lab = tmp_path / "lab"
    lab.mkdir()
    for p in preds:
        (lab / p.name).write_text(p.read_text("utf-8"), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["score", "--labels", str(lab), "--pred", str(out)]) == 0
    text = capsys.readouterr().out
    assert "평균: 100.0%" in text and "검증 실패율: 0.0%" in text


def test_run_cost_cap(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LLM_MOCK", "false")
    code = cli.main(run_args(tmp_path, "--yes", "--max-cost-usd", "0.0001"))
    assert code == 3 and not (tmp_path / "out").exists()
