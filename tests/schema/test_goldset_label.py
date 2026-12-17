"""정답셋 라벨(goldset-label) 스키마·판정·검증 CLI."""

import copy
import json

import pytest
from labelsamples import (
    DEADLINE,
    GPA,
    GRADE,
    INCOME,
    SOURCE_TEXT,
    base,
    complete_label,
    ev,
)

from sejong_pipeline.schema import goldset_label as gl
from sejong_pipeline.schema.validate import main, validate


def test_complete_label_is_valid_and_complete():
    doc = complete_label()
    assert validate("goldset-label", doc) == []
    assert gl.missing_fields(doc) == []
    assert gl.label_status(doc) == gl.COMPLETE


def test_incomplete_label_is_valid_but_lists_missing_fields():
    doc = base(conditions=[GRADE], schedule=[], none=["income"])
    assert validate("goldset-label", doc) == []
    assert gl.missing_fields(doc) == ["department", "grades", "schedule"]
    assert gl.label_status(doc) == gl.INCOMPLETE


def test_non_application_may_omit_everything_else():
    doc = base("result")
    assert validate("goldset-label", doc) == []
    assert gl.label_status(doc) == gl.EXCLUDED


def test_application_requires_conditions_schedule_none():
    doc = base()
    del doc["none"]
    assert any("none" in e for e in validate("goldset-label", doc))


def test_any_of_group_counts_for_its_scoring_types_and_allows_other_types():
    any_of = {"any_of": [[GPA, {"type": "special_status", "any_of": ["basic_livelihood"],
                                "evidence": ev("기초생활수급자")}], [INCOME]],
              "evidence": ev("또는")}
    doc = base(conditions=[any_of], schedule=[DEADLINE], none=["grade", "department"])
    assert validate("goldset-label", doc) == []
    assert gl.missing_fields(doc) == []


def test_evidence_required_on_conditions_and_steps():
    no_ev = {k: v for k, v in GRADE.items() if k != "evidence"}
    assert validate("goldset-label", base(conditions=[no_ev], schedule=[], none=[]))
    step = {k: v for k, v in DEADLINE.items() if k != "evidence"}
    assert validate("goldset-label", base(conditions=[], schedule=[step], none=[]))


def test_none_must_be_known_unique_keys():
    assert validate("goldset-label", base(none=["foo"]))
    assert validate("goldset-label", base(none=["grade", "grade"]))


def test_extra_keys_rejected_and_labeler_required():
    assert validate("goldset-label", base(llm_output={}))
    doc = base()
    doc["labeler"] = ""
    assert validate("goldset-label", doc)


def test_schedule_start_and_deadline_end_only_is_enough():
    first = {"step": "신청", "start": "2026-10-19", "is_deadline": False, "evidence": ev("2026년")}
    last = {"step": "마감", "end": "2026-11-06", "is_deadline": True, "evidence": ev("11월 6일(금)")}
    assert validate("goldset-label", base(schedule=[first, last])) == []


def test_semantic_conflict_none_vs_condition():
    doc = base(conditions=[GRADE], none=["grade"])
    assert gl.semantic_errors(doc)
    assert gl.semantic_errors(base("result", none=["grade"])) == []


@pytest.fixture
def goldset(tmp_path):
    d = tmp_path / "goldset" / "sejong_board"
    d.mkdir(parents=True)
    (d / "894852.txt").write_text(SOURCE_TEXT, encoding="utf-8")
    return tmp_path / "goldset"


def put(goldset, doc, name="894852"):
    (goldset / "sejong_board" / f"{name}.json").write_text(
        json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_cli_ok_and_reports_status_counts(goldset, capsys):
    put(goldset, complete_label())
    assert main(["--kind", "goldset-label", "--check-quotes", str(goldset)]) == 0
    assert "완료 1 · 미완료 0 · 제외(application 아님) 0" in capsys.readouterr().err


def test_cli_incomplete_passes_unless_require_complete(goldset, capsys):
    put(goldset, base(conditions=[GRADE], none=[]))
    assert main(["--kind", "goldset-label", str(goldset)]) == 0
    assert main(["--kind", "goldset-label", "--require-complete", str(goldset)]) == 1
    assert "미확정 필드" in capsys.readouterr().out


def test_cli_checks_quotes_and_department_codes(goldset, capsys):
    bad = copy.deepcopy(GRADE) | {"evidence": ev("원문에 없는 문장")}
    put(goldset, base(conditions=[bad], none=[]))
    assert main(["--kind", "goldset-label", "--check-quotes", str(goldset)]) == 1
    assert "원문에 없는 quote" in capsys.readouterr().out
    dept = {"type": "department", "include": ["no_such_dept"], "evidence": ev("2학년")}
    put(goldset, base(conditions=[dept], none=[]))
    assert main(["--kind", "goldset-label", str(goldset)]) == 1
    assert "no_such_dept" in capsys.readouterr().out


def test_cli_source_dir_finds_text_for_pilot_folder(goldset, tmp_path):
    pilot = tmp_path / "pilot" / "sejong_board"
    pilot.mkdir(parents=True)
    (pilot / "894852.json").write_text(json.dumps(complete_label(), ensure_ascii=False),
                                       encoding="utf-8")
    args = ["--kind", "goldset-label", "--check-quotes", str(tmp_path / "pilot")]
    assert main(args) == 1  # 옆에 .txt가 없다
    assert main([*args, "--source-dir", str(goldset)]) == 0


def test_cli_rejects_none_conflict(goldset):
    put(goldset, base(conditions=[GRADE], none=["grade"]))
    assert main(["--kind", "goldset-label", str(goldset)]) == 1


def test_special_status_any_of_key_is_not_a_group():
    status = {"type": "special_status", "any_of": ["disabled"], "evidence": ev("장애인")}
    doc = base(conditions=[status, GRADE], none=[])
    assert [c["type"] for c in gl.iter_conditions(doc)] == ["special_status", "completed_semesters"]


# --- PR #10 리뷰: 빈 quote, none 모순(일정 포함) ---

def test_blank_quote_is_rejected_even_if_it_is_a_substring_of_anything(goldset, capsys):
    from sejong_pipeline.schema.validate import quote_errors

    blank = copy.deepcopy(GRADE) | {"evidence": ev("  \n\t ")}
    doc = base(conditions=[blank], none=[])
    errs = quote_errors(doc, goldset / "sejong_board" / "894852.txt")
    assert errs and "빈 quote" in errs[0]
    put(goldset, doc)
    assert main(["--kind", "goldset-label", str(goldset)]) == 1  # --check-quotes 없이도
    assert "빈 quote" in capsys.readouterr().out


def test_none_schedule_conflicts_with_start_only_step():
    start_only = {"step": "신청", "start": "2026-10-19", "is_deadline": False, "evidence": ev("2026년")}
    doc = base(schedule=[start_only], none=["schedule"])
    errs = gl.semantic_errors(doc)
    assert errs and "schedule" in errs[0]
    assert gl.semantic_errors(base(schedule=[], none=["schedule"])) == []


def test_none_schedule_conflicts_with_deadline_step():
    assert gl.semantic_errors(base(schedule=[DEADLINE], none=["schedule"]))


def test_none_conflict_for_each_condition_field_incl_any_of():
    group = {"any_of": [[GPA], [INCOME]], "evidence": ev("또는")}
    errs = gl.semantic_errors(base(conditions=[group], none=["grades", "income"]))
    assert len(errs) == 2
