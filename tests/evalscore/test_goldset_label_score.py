"""라벨링 도구 형식 라벨의 채점·라벨 대 라벨 비교."""

import json

from labelsamples import CREDITS, GPA, GRADE, INCOME, base, complete_label

from sejong_pipeline.eval import __main__ as cli
from sejong_pipeline.eval import score as sc


def write(root, doc, sid="1", stype="sejong_board"):
    d = root / stype
    d.mkdir(parents=True, exist_ok=True)
    doc = {**doc, "source": {"type": stype, "source_id": sid}}  # 파일 이름 = source_id
    (d / f"{sid}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def pred_record(label: dict) -> dict:
    """라벨 내용을 그대로 담은 (전체 스키마 형태) 예측."""
    return {"notice_type": "application",
            "conditions": label["conditions"], "schedule": label["schedule"]}


def test_new_format_label_scores_against_prediction(tmp_path):
    label = complete_label()
    write(tmp_path / "l", label)
    write(tmp_path / "p", pred_record(label))
    r = sc.score(tmp_path / "l", tmp_path / "p")
    assert (r.labels, r.scored) == (1, 1)
    assert all(r.correct[f] == 1 for f in sc.FIELDS)


def test_none_field_means_no_condition_is_correct(tmp_path):
    label = complete_label()  # department는 none
    write(tmp_path / "l", label)
    pred = pred_record(label)
    pred["conditions"] = [*pred["conditions"], {
        "type": "department", "fields": ["natural"], "evidence": {"quote": "x"}}]
    write(tmp_path / "p", pred)
    r = sc.score(tmp_path / "l", tmp_path / "p")
    assert r.correct["학과"] == 0 and r.correct["학년"] == 1


def test_none_schedule_expects_no_dates(tmp_path):
    label = base(conditions=[GRADE, GPA, INCOME], none=["department", "schedule"])
    write(tmp_path / "l", label)
    write(tmp_path / "p", pred_record(label))
    r = sc.score(tmp_path / "l", tmp_path / "p")
    assert r.correct["신청기간"] == 1


def test_incomplete_and_non_application_labels_are_left_out(tmp_path):
    write(tmp_path / "l", complete_label(), "1")
    write(tmp_path / "l", base(conditions=[GRADE], none=[]), "2")  # 미완료
    write(tmp_path / "l", base("result", sid="3"), "3")  # 제외
    write(tmp_path / "p", pred_record(complete_label()), "1")
    r = sc.score(tmp_path / "l", tmp_path / "p")
    assert r.labels == 1
    assert [k[1] for k in r.incomplete] == ["2"] and [k[1] for k in r.excluded] == ["3"]
    assert r.extra_pred == []
    text = sc.format_report(r)
    assert "미완료 1건" in text and "제외(application 아님) 1건" in text


def test_full_schema_label_non_application_is_excluded_too(tmp_path):
    full = {"source": {"type": "sejong_board", "source_id": "9"}, "notice_type": "result",
            "conditions": []}
    write(tmp_path / "l", full, "9")
    write(tmp_path / "l", complete_label(), "1")
    r = sc.score(tmp_path / "l", tmp_path / "p_empty")
    assert r.labels == 1 and len(r.excluded) == 1


def test_score_cli_prints_left_out_counts(tmp_path, capsys):
    write(tmp_path / "l", complete_label())
    write(tmp_path / "l", base("other", sid="2"), "2")
    write(tmp_path / "p", pred_record(complete_label()))
    assert cli.main(["score", "--labels", str(tmp_path / "l"), "--pred", str(tmp_path / "p")]) == 0
    assert "제외(application 아님) 1건" in capsys.readouterr().out


def test_agree_lists_disagreements_per_field(tmp_path, capsys):
    a, b = complete_label(), complete_label()
    b["conditions"] = [GRADE, {**GPA, "min": 3.0}, CREDITS]  # 성적 다름, 소득 있음 vs 없음
    b["none"] = ["department", "income"]
    write(tmp_path / "a", a)
    write(tmp_path / "b", b)
    write(tmp_path / "a", base("result", sid="2"), "2")
    write(tmp_path / "b", base("result", sid="2"), "2")
    write(tmp_path / "a", complete_label(), "5")  # b에 없음
    assert cli.main(["agree", "--a", str(tmp_path / "a"), "--b", str(tmp_path / "b")]) == 0
    out = capsys.readouterr().out
    assert "비교 1건" in out and "A만 1건" in out
    assert "[성적] 불일치 1건" in out and "[소득분위] 불일치 1건" in out
    assert "[학년]" not in out and "sejong_board/1" in out
    assert "비교 제외" in out and "sejong_board/2" in out
    r = sc.agree(tmp_path / "a", tmp_path / "b")
    assert r.agree["학년"] == 1 and r.agree["성적"] == 0
    assert {d.field for d in r.diffs} == {"성적", "소득분위"}


def test_agree_needs_directories(tmp_path):
    assert cli.main(["agree", "--a", str(tmp_path / "x"), "--b", str(tmp_path)]) == 2
