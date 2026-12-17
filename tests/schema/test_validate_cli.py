"""정답셋 라벨 검증 CLI (`python -m sejong_pipeline.schema.validate`)."""

import copy
import json
import pathlib

import pytest

from sejong_pipeline.schema.validate import collect_quotes, main, normalize_ws

EX = pathlib.Path(__file__).parents[2] / "examples/records"

SOURCE_TEXT = """2026-2 성적향상장학금 신청 안내
1. 지원자격 : ‘정규학기 이내’ 재학중인 자
 - 직직전학기 성적 : 15학점 이상 취득하고   평점 3.0점 이상인 자
 - 직전학기 성적 : 15학점(최종학년 10학점)이상 취득하고 평점 3.5점 이상인 자
 ※ P/NP외 일반성적평가과목(Grade) 취득학점이 9학점(최종학년 6학점) 미만인 자 제외됨
2. 장학금액 : 100만원
 - 타장학금 수혜자는 등록금 범위 내에서 차액 지급
 - 타장학금을 전액 수혜한 자, 한국장학재단 이중지원자로 확인되는 자 제외
3. 신청기간 : 2026년 10월 19일(월) ~
   11월 6일(금) 오후4시까지
4. 제출서류 : 본인 명의 통장 사본 1부
"""


def label() -> dict:
    return json.loads((EX / "merit-improvement-2026-2.json").read_text(encoding="utf-8"))


@pytest.fixture
def goldset(tmp_path):
    d = tmp_path / "goldset" / "sejong_board"
    d.mkdir(parents=True)
    (d / "894852.txt").write_text(SOURCE_TEXT, encoding="utf-8")
    return tmp_path / "goldset"


def write_label(goldset: pathlib.Path, doc: dict, name: str = "894852") -> pathlib.Path:
    path = goldset / "sejong_board" / f"{name}.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def run(capsys, *argv) -> tuple[int, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out + out.err


def test_txt_files_ignored(goldset, capsys):
    write_label(goldset, label())
    (goldset / "manifest.csv").write_text("source,source_id\n", encoding="utf-8")
    code, out = run(capsys, "--kind", "eligibility", str(goldset))
    assert code == 0
    assert "1개 파일 검사, 0개 실패" in out


def test_empty_goldset_passes(goldset, capsys):
    code, out = run(capsys, "--kind", "eligibility", str(goldset))
    assert code == 0
    assert "0개 파일 검사" in out


def test_unknown_department_code_fails(goldset, capsys):
    doc = label()
    doc["conditions"].append({"type": "department", "include": ["computer_science", "nope_dept"],
                              "evidence": {"quote": "평점 3.5점 이상인 자"}})
    path = write_label(goldset, doc)
    code, out = run(capsys, "--kind", "eligibility", str(goldset))
    assert code == 1
    assert str(path) in out
    assert "nope_dept" in out
    assert "computer_science" not in out


def test_unknown_department_code_inside_any_of_fails(goldset, capsys):
    doc = label()
    ev = {"quote": "평점 3.5점 이상인 자"}
    doc["conditions"].append({"any_of": [
        [{"type": "department", "include": ["zzz_dept"], "evidence": ev}],
        [{"type": "grade_level", "values": [3], "basis": "current", "evidence": ev}]],
        "evidence": ev})
    write_label(goldset, doc)
    code, out = run(capsys, "--kind", "eligibility", str(goldset))
    assert code == 1
    assert "zzz_dept" in out


def test_known_department_code_passes(goldset, capsys):
    doc = label()
    doc["conditions"].append({"type": "department", "include": ["computer_science"],
                              "evidence": {"quote": "평점 3.5점 이상인 자"}})
    write_label(goldset, doc)
    assert run(capsys, "--kind", "eligibility", str(goldset))[0] == 0


def test_normalize_ws():
    assert normalize_ws("  a\n  b\t\tc  ") == "a b c"


def test_collect_quotes_everywhere():
    doc = label()
    doc["unparsed"] = [{"text": "x", "evidence": None}, {"text": "y", "evidence": {"quote": "q1"}}]
    quotes = [q for _, q in collect_quotes(doc)]
    assert "q1" in quotes
    assert "타장학금 수혜자는 등록금 범위 내에서 차액 지급" in quotes  # duplicate_rules
    assert "장학금액 : 100만원" in quotes  # tracks
    assert "본인 명의 통장 사본 1부" in quotes  # self_checks
    paths = [p for p, _ in collect_quotes(doc)]
    assert "$.conditions[0].evidence.quote" in paths


def test_check_quotes_passes_with_whitespace_normalization(goldset, capsys):
    doc = label()
    doc["schedule"][0]["evidence"]["quote"] = "2026년 10월 19일(월) ~ 11월 6일(금) 오후4시까지"
    doc["conditions"][1]["evidence"]["quote"] = "15학점 이상 취득하고 평점 3.0점 이상인 자"
    write_label(goldset, doc)
    code, out = run(capsys, "--kind", "eligibility", "--check-quotes", str(goldset))
    assert code == 0, out


def test_check_quotes_fails_on_missing_quote(goldset, capsys):
    doc = label()
    doc["conditions"][0]["evidence"]["quote"] = "정규학기 이내 재학중인 자 (원문에 없는 표현)"
    write_label(goldset, doc)
    code, out = run(capsys, "--kind", "eligibility", "--check-quotes", str(goldset))
    assert code == 1
    assert "$.conditions[0].evidence.quote" in out


def test_check_quotes_off_by_default(goldset, capsys):
    doc = label()
    doc["conditions"][0]["evidence"]["quote"] = "원문에 없는 문장"
    write_label(goldset, doc)
    assert run(capsys, "--kind", "eligibility", str(goldset))[0] == 0


def test_check_quotes_fails_without_source_txt(goldset, capsys):
    write_label(goldset, label(), name="999999")
    code, out = run(capsys, "--kind", "eligibility", "--check-quotes", str(goldset))
    assert code == 1
    assert "999999.txt" in out


def test_check_quotes_reports_each_failure_once_per_file(goldset, capsys):
    doc = copy.deepcopy(label())
    doc["conditions"][0]["evidence"]["quote"] = "없는 문장 1"
    doc["conditions"][1]["evidence"]["quote"] = "없는 문장 2"
    write_label(goldset, doc)
    code, out = run(capsys, "--kind", "eligibility", "--check-quotes", str(goldset))
    assert code == 1
    assert "1개 파일 검사, 1개 실패" in out
    assert "없는 문장 1" in out and "없는 문장 2" in out
