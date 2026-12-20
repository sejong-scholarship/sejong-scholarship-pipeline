"""구조화 실행 (일반 호출 · Batches). 저장 위치는 `handle` 콜백이 정한다 (DB 또는 파일).

- 일반 호출: 공고마다 `client.structure` → 후처리 → `handle`. API 오류가 연달아 나면 중단한다
  (비용 안전장치 — 같은 오류로 계속 부르지 않는다).
- Batches: 제출 → 상태 폴링 → 결과를 `custom_id`(= notice id)로 매칭. 제출하자마자 batch id를 상태 파일에
  적어 두므로 Ctrl+C로 끊어도 `--resume <batch_id>`로 결과만 수거할 수 있다.
"""

from __future__ import annotations

import json
import pathlib
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sejong_pipeline.schema.validate import normalize_ws
from sejong_pipeline.structuring import usage_log
from sejong_pipeline.structuring.postprocess import Outcome, process
from sejong_pipeline.structuring.prompt import source_text
from sejong_pipeline.structuring.types import LlmResult, LlmUsage, Notice

Handle = Callable[[Notice, Outcome], str]  # 저장하고 상태 문자열을 돌려준다
MAX_CONSECUTIVE_ERRORS = 3
POLL_SECONDS = 30.0


class BatchInterrupted(Exception):
    def __init__(self, batch_id: str):
        super().__init__(batch_id)
        self.batch_id = batch_id


@dataclass
class Summary:
    counts: Counter = field(default_factory=Counter)
    usage: LlmUsage = field(default_factory=LlmUsage)
    cost_usd: float = 0.0
    quotes_total: int = 0
    quotes_failed: int = 0
    moved_to_unparsed: int = 0
    aborted: bool = False
    errors: list[str] = field(default_factory=list)
    outcomes: dict[str, Outcome] = field(default_factory=dict)


def _finish(summary: Summary, notice: Notice, result: LlmResult, handle: Handle, *,
            model: str, mode: str, mock: bool, usage_path: pathlib.Path | None) -> None:
    outcome = process(notice, result, normalize_ws(source_text(notice)))
    status = handle(notice, outcome)
    summary.counts[status if outcome.ok or status != "failed" else f"failed:{outcome.reason}"] += 1
    summary.outcomes[notice.id] = outcome
    summary.quotes_total += outcome.quotes_total
    summary.quotes_failed += outcome.quotes_failed
    summary.moved_to_unparsed += len(outcome.moved)
    summary.usage += result.usage
    if usage_path is not None:
        summary.cost_usd += usage_log.append(usage_path, notice_id=notice.id, model=model,
                                             usage=result.usage, mode=mode, mock=mock)


def run_sync(notices: list[Notice], client, handle: Handle, *, mock: bool,
             usage_path: pathlib.Path | None, progress: Callable[[str], None] = lambda s: None,
             should_stop: Callable[[], bool] | None = None) -> Summary:
    """`should_stop`(관리자 화면 워커용)이 참이면 다음 공고를 시작하기 전에 멈춘다 (그때까지 분은 저장됨)."""
    summary = Summary()
    consecutive = 0
    for i, notice in enumerate(notices, 1):
        if should_stop is not None and should_stop():
            break
        try:
            result = client.structure(notice)
        except Exception as e:  # noqa: BLE001  SDK 오류 (인증·한도·네트워크 …) — 공고 상태는 건드리지 않는다
            consecutive += 1
            summary.counts["api_error"] += 1
            summary.errors.append(f"{notice.id}: {type(e).__name__}: {str(e)[:200]}")
            progress(f"[{i}/{len(notices)}] API 오류 ({type(e).__name__}) — 건너뜀")
            if consecutive >= MAX_CONSECUTIVE_ERRORS:
                summary.aborted = True
                progress(f"API 오류가 {consecutive}번 연속 — 중단한다")
                break
            continue
        consecutive = 0
        _finish(summary, notice, result, handle, model=client.model, mode="sync", mock=mock,
                usage_path=usage_path)
        progress(f"[{i}/{len(notices)}] {notice.source_id} → {_last(summary, notice)}")
    return summary


def _last(summary: Summary, notice: Notice) -> str:
    o = summary.outcomes[notice.id]
    return "저장 대상" if o.ok else f"실패({o.reason})"


# --- Batches ---

def _state_path(state_dir: pathlib.Path, batch_id: str) -> pathlib.Path:
    return state_dir / f"{batch_id}.json"


def save_batch_state(state_dir: pathlib.Path, batch_id: str, notices: list[Notice],
                     mock: bool) -> None:
    """제출 직후 batch id·공고 목록·공고별 `content_hash`(제출 시점 원문)를 적어 둔다.

    `collected`는 결과를 수거해 처리하면 true가 된다 (미수거 배치에 같은 공고를 또 제출하지 않게)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    _state_path(state_dir, batch_id).write_text(json.dumps({
        "batch_id": batch_id, "mock": mock, "collected": False,
        "notice_ids": [n.id for n in notices],
        "content_hashes": {n.id: n.content_hash for n in notices},
        "created_at": datetime.now(UTC).isoformat(timespec="seconds")}, indent=1),
        encoding="utf-8")


def mark_batch_collected(state_dir: pathlib.Path, batch_id: str) -> None:
    path = _state_path(state_dir, batch_id)
    state = json.loads(path.read_text(encoding="utf-8"))
    state["collected"] = True
    state["collected_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    path.write_text(json.dumps(state, indent=1), encoding="utf-8")


def pending_batches(state_dir: pathlib.Path, notice_ids, *, mock: bool) -> dict[str, list[str]]:
    """아직 수거하지 않은 배치 중 `notice_ids`와 겹치는 것 `{batch_id: [겹치는 공고 id]}`.

    mock 배치와 실제 배치는 서로 막지 않는다 (mock은 비용이 없다)."""
    wanted = set(notice_ids)
    found: dict[str, list[str]] = {}
    for path in sorted(state_dir.glob("*.json")) if state_dir.is_dir() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(state, dict) or "notice_ids" not in state or state.get("collected"):
            continue  # `.mock.json`(가짜 결과 저장소) 등은 상태 파일이 아니다
        if bool(state.get("mock")) != mock:
            continue
        overlap = sorted(wanted & set(state["notice_ids"]))
        if overlap:
            found[state.get("batch_id", path.stem)] = overlap
    return found


def load_batch_state(state_dir: pathlib.Path, batch_id: str) -> dict:
    path = _state_path(state_dir, batch_id)
    if not path.exists():
        raise FileNotFoundError(f"배치 상태 파일이 없다: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def wait_for_batch(client, batch_id: str, *, poll_seconds: float = POLL_SECONDS,
                   sleep: Callable[[float], None] = time.sleep,
                   progress: Callable[[str], None] = lambda s: None) -> None:
    """`ended`가 될 때까지 폴링. Ctrl+C면 `BatchInterrupted` (batch id는 이미 저장돼 있다)."""
    try:
        while True:
            status = client.batch_status(batch_id)
            progress(f"배치 {batch_id}: {status}")
            if status == "ended":
                return
            sleep(poll_seconds)
    except KeyboardInterrupt:
        raise BatchInterrupted(batch_id) from None


def collect_batch(client, batch_id: str, notices: list[Notice], handle: Handle, *, mock: bool,
                  usage_path: pathlib.Path | None,
                  submitted_hashes: dict[str, str | None] | None = None) -> Summary:
    """배치 결과를 `custom_id`로 공고와 맞춰 처리한다. 결과가 없는 공고는 `missing`.

    `submitted_hashes`(제출 시점 `content_hash`)가 있으면 지금 원문과 다른 공고의 결과는 버린다
    (`skipped_changed`, 공고는 collected 그대로 → 다음 실행에서 다시 구조화). usage는 이미 쓴 비용이라 기록한다."""
    summary = Summary()
    results = client.batch_results(batch_id)
    by_id = {n.id: n for n in notices}
    for custom_id, result in results.items():
        notice = by_id.get(custom_id)
        if notice is None:
            summary.counts["unknown_custom_id"] += 1
            continue
        if result.stop_reason and result.stop_reason.startswith("batch_"):
            summary.counts[result.stop_reason] += 1  # errored/expired/canceled: 상태 유지, 다시 시도
            continue
        if submitted_hashes is not None and submitted_hashes.get(custom_id) != notice.content_hash:
            summary.counts["skipped_changed"] += 1
            summary.usage += result.usage
            if usage_path is not None:
                summary.cost_usd += usage_log.append(
                    usage_path, notice_id=notice.id, model=client.model, usage=result.usage,
                    mode="batch", mock=mock, note="원문이 바뀌어 결과 폐기")
            continue
        _finish(summary, notice, result, handle, model=client.model, mode="batch", mock=mock,
                usage_path=usage_path)
    summary.counts["missing"] += len(set(by_id) - set(results))
    return summary
