"""`LLM_MOCK=true`용 가짜 클라이언트 — 네트워크·API 키 없이 결정적인 가짜 응답. 출력은 실제 모델처럼 **평평한 형태**(`flat.py`)다.

공고 원문에서 간단한 규칙(정규식)으로 레코드를 만든다. 근거 `quote`는 원문에서 실제로 잘라 쓴다.
테스트에서는 `scenarios={notice_id: 시나리오}`로 일부러 틀린 출력을 낼 수 있다:
`bad_quote`(원문에 없는 quote) · `refusal` · `truncated`(JSON이 잘림 + max_tokens) ·
`invalid_json` · `invalid_schema`(스키마 위반) · `not_application`.
정확도 평가가 아니라 배선(프롬프트→저장→평가 도구) 확인용이라 추출 품질은 낮다.
"""

from __future__ import annotations

import json
import pathlib
import re
import uuid
from collections.abc import Mapping

from sejong_pipeline.structuring import MODEL
from sejong_pipeline.structuring.cost import estimate_tokens, fixed_prefix_tokens
from sejong_pipeline.structuring.flat import record_to_flat
from sejong_pipeline.structuring.prompt import build_user_message
from sejong_pipeline.structuring.types import LlmResult, LlmUsage, Notice

SCENARIOS = ("bad_quote", "refusal", "truncated", "invalid_json", "invalid_schema",
             "not_application")

_DATE = re.compile(r"(\d{4})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?")
_DATE_NO_YEAR = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_AMOUNT = re.compile(r"(\d[\d,]*)\s*만\s*원")
_TERM = re.compile(r"(20\d\d)\s*[-–]\s*([12])")
_GRADE = re.compile(r"([1-4])\s*학년")
_GPA = re.compile(r"평점\s*(?:평균\s*)?([0-4](?:\.\d+)?)\s*점?\s*이상")
_CREDITS = re.compile(r"(\d{1,2})\s*학점\s*이상")
_INCOME = re.compile(r"(\d{1,2})\s*구간\s*이하")
_STEM = re.compile(r"이공계|공학계열|자연과학")
_ENROLL = re.compile(r"재학\s*중인|재학생|재학중")
_SELF = re.compile(r"[^\n.。]*징계[^\n.。]*")
_UNPARSED = re.compile(r"[^\n.。]*(?:토익|TOEIC|어학|수상 실적)[^\n.。]*")


def _line_around(text: str, m: re.Match) -> str:
    start = text.rfind("\n", 0, m.start()) + 1
    end = text.find("\n", m.end())
    return text[start: end if end != -1 else len(text)].strip()


def _iso(y: str, mo: str, d: str) -> str:
    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"


def build_record(notice: Notice) -> dict:
    """규칙 기반 가짜 레코드. 항상 스키마를 만족하고 모든 quote가 원문(제목·본문·첨부)에 있다."""
    text = "\n".join([notice.title, notice.body_text, *(a.text for a in notice.attachments)])
    term = _TERM.search(notice.title)
    if term:
        target = {"year": int(term[1]), "semester": int(term[2])}
    elif notice.posted_on:
        d = notice.posted_on
        target = ({"year": d.year, "semester": 1} if 3 <= d.month <= 8 else
                  {"year": d.year if d.month >= 9 else d.year - 1, "semester": 2})
    else:
        target = None

    sched = {"step": "신청", "is_deadline": True, "evidence": {"quote": notice.title}}
    first = _DATE.search(text)
    if first:
        line = _line_around(text, first)
        sched["start"] = _iso(*first.groups())
        rest = _DATE.search(text, first.end()) if "\n" not in text[first.end(): first.end() + 40] \
            else None
        short = _DATE_NO_YEAR.search(line[line.find(first[0]) + len(first[0]):])
        if rest and "\n" not in text[first.end(): rest.start()]:
            sched["end"] = _iso(*rest.groups())
        elif short:
            sched["end"] = _iso(first[1], short[1], short[2])
        else:
            del sched["start"]
            sched["end"] = _iso(*first.groups())
        sched["evidence"] = {"quote": line}

    amount = _AMOUNT.search(text)
    track = {"amount": {"kind": "unknown"}, "nature": "unknown", "duplicate_rules": [],
             "evidence": {"quote": notice.title}}
    if amount:
        track["amount"] = {"kind": "fixed_krw", "value": int(amount[1].replace(",", "")) * 10000}
        track["evidence"] = {"quote": _line_around(text, amount)}

    conds: list[dict] = []

    def cond(m: re.Match | None, **body):
        if m:
            # 후처리의 quote 최소 길이(6자)를 넘기도록 매치가 든 줄 전체를 근거로 쓴다
            conds.append({**body, "evidence": {"quote": _line_around(text, m)}})

    cond(_ENROLL.search(text), type="enrollment", statuses=["enrolled"])
    g = _GRADE.search(text)
    cond(g, type="grade_level", values=[int(g[1])] if g else [], basis="current")
    gpa = _GPA.search(text)
    cond(gpa, type="gpa", term="prev", min=min(float(gpa[1]), 4.5) if gpa else 0, scale=4.5)
    cr = _CREDITS.search(text)
    cond(cr, type="credits", term="prev", min=int(cr[1]) if cr else 0, scope="all")
    inc = _INCOME.search(text)
    cond(inc, type="income", basis="kosaf_bracket", max=int(inc[1]) if inc else 0)
    cond(_STEM.search(text), type="department", fields=["natural", "engineering"])

    self_checks = [{"text": m[0].strip(), "evidence": {"quote": m[0].strip()}}
                   for m in [_SELF.search(text)] if m]
    unparsed = [{"text": m[0].strip(), "evidence": {"quote": m[0].strip()}}
                for m in [_UNPARSED.search(text)] if m]

    record: dict = {
        "schema_version": "1",
        "source": {"type": notice.record_source_type, "source_id": notice.source_id},
        "notice_type": "application",
        "name": notice.title[:200],
        "category": "external_direct" if notice.source == "kosaf_api" else "internal",
        "apply_route": "institution" if notice.source == "kosaf_api" else "school",
        "schedule": [sched], "track_selection": "single", "tracks": [track],
        "conditions": conds, "self_checks": self_checks, "unparsed": unparsed, "documents": [],
    }
    if target:
        record["target_term"] = target
    if notice.organization:
        record["organization"] = notice.organization
    return record


def _apply_scenario(record: dict, scenario: str) -> str:
    if scenario == "bad_quote":
        record["conditions"].append({"type": "age", "max": 29,
                                     "evidence": {"quote": "원문에 절대 없는 문장 ㅋㅌㅍㅎ"}})
    elif scenario == "invalid_schema":
        record["conditions"].append({"type": "gpa", "min": 9.9, "scale": 4.5, "term": "prev",
                                     "evidence": record["tracks"][0]["evidence"]})
        del record["tracks"]
    elif scenario == "not_application":
        record = {"schema_version": "1", "source": record["source"], "notice_type": "result",
                  "name": record["name"]}
    text = json.dumps(record_to_flat(record), ensure_ascii=False)  # 모델은 평평한 형태로 낸다
    if scenario == "invalid_json":
        return text[: len(text) // 2]
    return text


class MockClient:
    """`StructuringClient` + `BatchClient`의 가짜 구현."""

    model = MODEL

    def __init__(self, scenarios: Mapping[str, str] | None = None,
                 state_dir: pathlib.Path | None = None):
        self.scenarios = dict(scenarios or {})
        self.state_dir = state_dir  # 배치 결과를 프로세스 사이에 넘길 때 (`--resume` 확인용)
        self.calls: list[str] = []
        self._batches: dict[str, dict[str, LlmResult]] = {}
        self._first = True

    def structure(self, notice: Notice) -> LlmResult:
        self.calls.append(notice.id)
        scenario = self.scenarios.get(notice.id)
        user = build_user_message(notice)
        in_tokens = estimate_tokens(user)
        prefix = fixed_prefix_tokens()
        cache_read, cache_write = (0, prefix) if self._first else (prefix, 0)
        self._first = False
        if scenario == "refusal":
            return LlmResult(None, "refusal", LlmUsage(in_tokens, 0, cache_read, cache_write))
        text = _apply_scenario(build_record(notice), scenario or "")
        if scenario == "truncated":
            text = text[: len(text) // 2]
            stop = "max_tokens"
        else:
            stop = "end_turn"
        return LlmResult(text, stop, LlmUsage(in_tokens, estimate_tokens(text), cache_read,
                                              cache_write))

    # --- Batches (가짜: 제출 즉시 끝남) ---
    def submit_batch(self, notices: list[Notice]) -> str:
        batch_id = "msgbatch_mock_" + uuid.uuid4().hex[:12]
        self._batches[batch_id] = {n.id: self.structure(n) for n in notices}
        if self.state_dir:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            data = {k: {"record_json": r.record_json, "stop_reason": r.stop_reason,
                        "usage": vars(r.usage)} for k, r in self._batches[batch_id].items()}
            (self.state_dir / f"{batch_id}.mock.json").write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return batch_id

    def batch_status(self, batch_id: str) -> str:
        return "ended"

    def batch_results(self, batch_id: str) -> dict[str, LlmResult]:
        if batch_id not in self._batches and self.state_dir:
            path = self.state_dir / f"{batch_id}.mock.json"
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
                self._batches[batch_id] = {
                    k: LlmResult(v["record_json"], v["stop_reason"], LlmUsage(**v["usage"]))
                    for k, v in raw.items()}
        if batch_id not in self._batches:
            raise KeyError(f"가짜 배치를 찾을 수 없음: {batch_id}")
        return self._batches[batch_id]
