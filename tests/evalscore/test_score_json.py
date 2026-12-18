"""채점 결과 JSON 내보내기 (그래프·표용)."""

import json

from labelsamples import complete_label
from test_goldset_label_score import pred_record, write

from sejong_pipeline.eval import __main__ as cli
from sejong_pipeline.eval import score as sc


def _setup(tmp_path):
    label = complete_label()
    write(tmp_path / "l", label, sid="1")
    write(tmp_path / "l", label, sid="2")
    write(tmp_path / "p", pred_record(label), sid="1")
    wrong = pred_record(label)
    wrong["notice_type"] = "result"
    write(tmp_path / "p", wrong, sid="2")
    return label


def test_to_json_has_field_scores_and_per_notice_results(tmp_path):
    _setup(tmp_path)
    d = sc.to_json(sc.score(tmp_path / "l", tmp_path / "p"))
    assert d["labels"] == 2 and d["scored"] == 2
    assert d["fields"]["학년"] == {"correct": 1, "total": 2, "accuracy": 0.5}
    assert d["mean"] == 0.5
    notices = {n["source_id"]: n for n in d["notices"]}
    assert notices["1"]["fields"] == dict.fromkeys(sc.FIELDS, True)
    assert notices["2"]["fields"] == dict.fromkeys(sc.FIELDS, False)
    assert notices["2"]["source_type"] == "sejong_board"
    assert {c["source_id"] for c in d["wrong"]["학년"]} == {"2"}
    json.dumps(d, ensure_ascii=False)  # 직렬화 가능


def test_to_json_includes_run_stats_when_present(tmp_path):
    _setup(tmp_path)
    (tmp_path / "p" / "_run.json").write_text(json.dumps(
        {"model": "m", "mock": False, "counts": {"saved": 2}, "quotes_total": 4, "quotes_failed": 1,
         "usage": {"input": 10}, "cost_usd": 0.01, "per_notice": {}}), encoding="utf-8")
    d = sc.to_json(sc.score(tmp_path / "l", tmp_path / "p"))
    assert d["run"] == {"model": "m", "mock": False, "counts": {"saved": 2},
                        "usage": {"input": 10}, "cost_usd": 0.01}
    assert d["quotes"] == {"total": 4, "failed": 1}


def test_cli_score_writes_json_file(tmp_path):
    _setup(tmp_path)
    out = tmp_path / "out" / "score.json"
    rc = cli.main(["score", "--labels", str(tmp_path / "l"), "--pred", str(tmp_path / "p"),
                   "--json", str(out)])
    assert rc == 0
    assert json.loads(out.read_text(encoding="utf-8"))["mean"] == 0.5
