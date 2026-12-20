"""구조화 실행 루프 (관리자 화면 → `structuring_runs`, ADR-012). 수집 루프와 별도 스레드·별도 DB 연결.

상태 흐름 (BE가 요청·승인·취소를 쓰고, 워커는 아래만 바꾼다):

    estimating ─(대상·비용 계산, API 호출 없음)→ awaiting_approval   (대상 0건이면 바로 succeeded)
    queued ─(워커가 가져가며 다시 계산·상한 확인)→ running → succeeded | failed | cancelled
    estimating·running인데 heartbeat가 5분 넘게 없으면 failed ("worker lost")

기존 `structure` CLI의 함수를 그대로 쓴다 (대상 선택 `db.select_notices` · 제외 `split_oversized` ·
추정 `estimate_run` · `runner.run_sync` · 배치 `submit/wait/collect_batch` · 저장 `db.apply_outcome` ·
usage 로그). CLI 동작은 바꾸지 않는다.

- 일반 호출: 공고 사이마다 `cancel_requested`를 확인해 멈춘다 (그때까지 처리분은 저장됨).
- 배치: 제출 뒤에는 취소하지 않는다 (이미 과금). 취소 요청을 보면 info 한 줄만 쓰고 결과를 기다린다.
- 진행·heartbeat는 최소 `HEARTBEAT_INTERVAL`(10초)마다. 배치를 기다리는 동안에도 계속 갱신한다.
- API 키(`ANTHROPIC_API_KEY`)는 클라이언트를 만들 때만 쓰고 어디에도 출력·기록하지 않는다
  (로그 줄은 `RunLogWriter`가 키·DB 비밀번호를 가린다).
"""

from __future__ import annotations

import pathlib
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import psycopg

from sejong_pipeline.collect import env_flag
from sejong_pipeline.structuring import MODEL, db, runner
from sejong_pipeline.structuring.cost import HIGH_TIER_PROMPT_TOKENS, estimate_run, split_oversized
from sejong_pipeline.structuring.mock import MockClient
from sejong_pipeline.structuring.postprocess import Outcome
from sejong_pipeline.structuring.runner import BatchInterrupted, Summary
from sejong_pipeline.structuring.types import Notice
from sejong_pipeline.worker import structuring_db as sdb
from sejong_pipeline.worker.logs import RunLogWriter, one_line, redact, secret_values

KEY_ENV = "ANTHROPIC_API_KEY"
MOCK_ENV = "LLM_MOCK"
MAX_COST_ENV = "STRUCTURING_MAX_COST_USD"
STRUCTURED_ENV = "LLM_STRUCTURED_OUTPUT"
DEFAULT_MAX_COST_USD = 2.0
DEFAULT_LIMIT = 50
MAX_LIMIT = 2000
APPROVED_COST_MARGIN = 1.1
HEARTBEAT_INTERVAL = 10.0
CANCEL_CHECK_INTERVAL = 1.0
BATCH_POLL_SECONDS = 30.0
REAP_INTERVAL = 30.0
DEFAULT_DATA_DIR = pathlib.Path("data")

MSG_NO_KEY = "워커에 ANTHROPIC_API_KEY가 없음"
MSG_COST_CHANGED = "대상이 바뀌어 예상 비용이 승인값을 넘음 — 다시 요청하세요"
MSG_NO_TARGETS = "구조화할 공고가 없음"
MSG_BATCH_NO_CANCEL = "배치 제출 뒤라 취소할 수 없어 결과를 기다린다"
MSG_STOPPED = "워커 종료로 취소 (Ctrl+C)"
MSG_ABORTED = "API 오류가 연속으로 발생해 중단"
MSG_MOCK_CHANGED = "워커의 LLM_MOCK 설정이 비용 계산 때와 달라짐 — 다시 요청하세요"

COUNT_KEYS = ("published", "hidden", "failed", "skipped_admin", "skipped_changed", "missing",
              "structured")
FAILED_REASONS = ("invalid_output", "truncated", "refusal")

ClientFactory = Callable[[Mapping[str, str], pathlib.Path], object]


# ---------- 환경·옵션 ----------

def max_cost_usd(env: Mapping[str, str]) -> float:
    raw = (env.get(MAX_COST_ENV) or "").strip()
    if not raw:
        return DEFAULT_MAX_COST_USD
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MAX_COST_USD
    return value if value > 0 else DEFAULT_MAX_COST_USD


def is_mock(env: Mapping[str, str]) -> bool:
    return env_flag(env.get(MOCK_ENV))


def default_client_factory(env: Mapping[str, str], state_dir: pathlib.Path):
    """`LLM_MOCK`이면 가짜, 아니면 실제 클라이언트 (키는 여기서만 읽는다)."""
    if is_mock(env):
        return MockClient(state_dir=state_dir)
    from sejong_pipeline.structuring.anthropic_client import AnthropicClient

    return AnthropicClient(api_key=env[KEY_ENV],
                           structured=env_flag(env.get(STRUCTURED_ENV)))


@dataclass(frozen=True)
class Options:
    source: str | None = None
    limit: int = DEFAULT_LIMIT
    batch: bool = False
    retry_failed: bool = False


def parse_options(raw: Mapping) -> Options:
    """`{source?, limit?, batch?, retryFailed?}` → `Options`. 틀리면 ValueError."""
    source = raw.get("source")
    if source is not None and source not in db.SOURCES:
        raise ValueError(f"source는 {', '.join(db.SOURCES)} 중 하나여야 한다: {source!r}")
    limit = raw.get("limit", DEFAULT_LIMIT)
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit는 1~{MAX_LIMIT} 정수여야 한다: {limit!r}")
    for key in ("batch", "retryFailed"):
        if raw.get(key) is not None and not isinstance(raw[key], bool):
            raise ValueError(f"{key}는 true/false여야 한다: {raw[key]!r}")
    return Options(source, limit, raw.get("batch") is True, raw.get("retryFailed") is True)


@dataclass
class Computed:
    notices: list[Notice]
    excluded: int
    estimate: dict
    worst_cost: float  # 상한과 비교하는 값 (mock이면 0 — CLI와 같다)


def compute_estimate(conn: psycopg.Connection, opts: Options, env: Mapping[str, str]) -> Computed:
    """대상 선택 + 비용 추정 (CLI `--dry-run`과 같은 함수, API 호출 없음)."""
    notices = db.select_notices(conn, source=opts.source, limit=opts.limit,
                                retry_failed=opts.retry_failed)
    notices, excluded = split_oversized(notices)
    est = estimate_run(notices, batch=opts.batch)
    mock = is_mock(env)
    limit_usd = max_cost_usd(env)
    effective = 0.0 if mock else est.worst_cost_usd
    has_key = mock or bool(env.get(KEY_ENV))
    estimate = {
        "targets": len(notices), "excluded": len(excluded),
        "mode": "batch" if opts.batch else "sync", "model": MODEL,
        "inputTokens": est.input_tokens, "outputTokens": est.output_tokens,
        "estCostUsd": round(est.cost_usd, 4), "worstCostUsd": round(est.worst_cost_usd, 4),
        "limitUsd": limit_usd,
        "allowed": bool(notices) and effective <= limit_usd and has_key,
        "mock": mock,
    }
    return Computed(notices, len(excluded), estimate, effective)


def empty_result(*, mock: bool, cancelled: bool = False) -> dict:
    return {"counts": dict.fromkeys(COUNT_KEYS, 0), "failedReasons": dict.fromkeys(FAILED_REASONS, 0),
            "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "costUsd": 0.0, "batchId": None, "quotesTotal": 0, "quotesFailed": 0,
            "unparsedMoved": 0, "mock": mock, "cancelled": cancelled}


def build_result(summary: Summary, *, mock: bool, cancelled: bool, batch_id: str | None) -> dict:
    result = empty_result(mock=mock, cancelled=cancelled)
    counts = result["counts"]
    for key, n in summary.counts.items():
        if key == "failed" or key.startswith("failed:"):
            counts["failed"] += n
            reason = key.partition(":")[2]
            if reason in result["failedReasons"]:
                result["failedReasons"][reason] += n
        elif key in counts:
            counts[key] += n
    u = summary.usage
    result["usage"] = {"input": u.input, "output": u.output, "cacheRead": u.cache_read,
                       "cacheWrite": u.cache_write}
    result["costUsd"] = round(summary.cost_usd, 6)
    result["batchId"] = batch_id
    result["quotesTotal"] = summary.quotes_total
    result["quotesFailed"] = summary.quotes_failed
    result["unparsedMoved"] = summary.moved_to_unparsed
    return result


def summary_line(result: dict) -> str:
    c, r, u = result["counts"], result["failedReasons"], result["usage"]
    extra = [f"{k} {c[k]}" for k in ("skipped_admin", "skipped_changed", "missing", "structured")
             if c[k]]
    return (f"끝: 게시 {c['published']} · 숨김 {c['hidden']} · 실패 {c['failed']} "
            f"(invalid_output {r['invalid_output']}, truncated {r['truncated']}, "
            f"refusal {r['refusal']})" + "".join(f" · {e}" for e in extra)
            + f" · usage 입력 {u['input']:,} 출력 {u['output']:,} 캐시읽기 {u['cacheRead']:,} "
              f"캐시쓰기 {u['cacheWrite']:,} · 비용 ${result['costUsd']:.4f}"
            + (" (mock — 비용 0)" if result["mock"] else "")
            + (" · 취소됨" if result["cancelled"] else ""))


# ---------- 워커 ----------

class StructuringWorker:
    def __init__(self, conn: psycopg.Connection, *, wid: str, env: Mapping[str, str],
                 stop: Callable[[], bool], data_dir: pathlib.Path = DEFAULT_DATA_DIR,
                 client_factory: ClientFactory = default_client_factory,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 batch_poll_seconds: float = BATCH_POLL_SECONDS,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL,
                 cancel_interval: float = CANCEL_CHECK_INTERVAL,
                 reap_interval: float = REAP_INTERVAL):
        self.conn, self.wid, self.env, self.stop = conn, wid, env, stop
        self.data_dir = pathlib.Path(data_dir)
        self.client_factory, self.clock, self.sleep = client_factory, clock, sleep
        self.batch_poll_seconds = batch_poll_seconds
        self.heartbeat_interval = heartbeat_interval
        self.cancel_interval = cancel_interval
        self.reap_interval = reap_interval
        self.secrets = secret_values(env)
        self._last_reap: float | None = None

    # ---------- 루프 ----------

    def reap(self, *, force: bool = False) -> None:
        t = self.clock()
        if not force and self._last_reap is not None and t - self._last_reap < self.reap_interval:
            return
        self._last_reap = t
        for run_id in sdb.reap_stale_runs(self.conn):
            print(f"멈춘 구조화 실행 정리: {run_id} → failed (worker lost)", flush=True)

    def step(self) -> bool:
        """처리할 일 1건(계산 또는 실행)을 하고 했으면 참."""
        self.reap()
        run = sdb.claim_estimating(self.conn, self.wid)
        if run is not None:
            print(f"구조화 비용 계산: {run.id}", flush=True)
            self.estimate(run)
            return True
        run = sdb.claim_queued(self.conn, self.wid)
        if run is not None:
            print(f"구조화 실행 시작: {run.id}", flush=True)
            status = self.execute(run)
            print(f"구조화 실행 끝: {run.id} → {status}", flush=True)
            return True
        return False

    def loop(self, *, poll: float, once: bool) -> None:
        self.reap(force=True)
        while not self.stop():
            try:
                took = self.step()
            except psycopg.OperationalError as e:
                print(f"구조화 루프 DB 연결 오류 — 이 스레드를 멈춘다: {self._safe(e)}",
                      file=sys.stderr, flush=True)
                return
            except Exception as e:  # noqa: BLE001 — 한 건의 예기치 못한 오류로 루프를 죽이지 않는다
                print(f"구조화 루프 오류: {type(e).__name__}: {self._safe(e)}",
                      file=sys.stderr, flush=True)
                took = False
            if once:
                return
            if took:
                continue
            deadline = self.clock() + poll
            while not self.stop() and self.clock() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - self.clock())))

    def _safe(self, e: BaseException) -> str:
        return one_line(redact(str(e), self.secrets), 300)

    def _log(self, run_id) -> RunLogWriter:
        return RunLogWriter(self.conn, "structuring", run_id, secrets=self.secrets).resume()

    # ---------- estimating ----------

    def estimate(self, run: sdb.StructuringRun) -> None:
        log = self._log(run.id)
        try:
            opts = parse_options(run.options)
            log.info(f"예상 비용 계산 시작 — 출처 {opts.source or '전체'} · 최대 {opts.limit}건 · "
                     f"{'배치' if opts.batch else '일반 호출'}"
                     f"{' · 실패 공고 포함' if opts.retry_failed else ''}")
            computed = compute_estimate(self.conn, opts, self.env)
        except Exception as e:  # noqa: BLE001
            msg = one_line(redact(f"계산 실패: {type(e).__name__}: {e}", self.secrets))
            log.write("error", msg, final=True)
            sdb.finish_run(self.conn, run.id, worker_id=self.wid, status="failed", result=None,
                           error=msg, from_status="estimating")
            return
        est = computed.estimate
        log.info(f"대상 {est['targets']}건 · 모드 {est['mode']} · 예상 ${est['estCostUsd']:.4f} · "
                 f"최악 ${est['worstCostUsd']:.4f} · 상한 ${est['limitUsd']:g}"
                 + (" · mock" if est["mock"] else ""))
        if est["excluded"]:
            log.warning(f"제외 {est['excluded']}건 — 입력 추정이 {HIGH_TIER_PROMPT_TOKENS:,} 토큰을 "
                     "넘는다")
        if not est["mock"] and not self.env.get(KEY_ENV):
            log.error(MSG_NO_KEY)
        elif est["targets"] and not est["allowed"]:
            log.warning("최악 비용이 상한을 넘어 승인할 수 없음 — 최대 건수를 줄여 다시 요청하세요")
        if est["targets"] == 0:
            log.write("info", MSG_NO_TARGETS, final=True)
            sdb.write_estimate(self.conn, run.id, self.wid, est, status="succeeded",
                               result=empty_result(mock=est["mock"]))
        else:
            sdb.write_estimate(self.conn, run.id, self.wid, est, status="awaiting_approval")

    # ---------- running ----------

    def execute(self, run: sdb.StructuringRun) -> str:
        log = self._log(run.id)
        state = _RunState(run, log, self)

        def fail(msg: str, result: dict | None = None) -> str:
            msg = one_line(redact(msg, self.secrets))
            log.write("error", msg, final=True)
            sdb.finish_run(self.conn, run.id, worker_id=self.wid, status="failed",
                           result=result, error=msg, progress=state.progress)
            return "failed"

        try:
            return self._execute(run, log, state, fail)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 행에 기록하고 워커는 계속 돈다
            return fail(f"{type(e).__name__}: {e}", state.partial_result())

    def _execute(self, run, log: RunLogWriter, state: _RunState, fail) -> str:
        try:
            opts = parse_options(run.options)
        except ValueError as e:
            return fail(f"옵션 오류: {e}")
        mock = is_mock(self.env)
        # mock으로 계산·승인한 실행을 실제 API로 돌리지 않는다 (관리자는 "API 호출 안 함"을 보고 승인했다)
        if bool((run.estimate or {}).get("mock")) != mock:
            return fail(MSG_MOCK_CHANGED)
        if not mock and not self.env.get(KEY_ENV):
            return fail(MSG_NO_KEY)
        computed = compute_estimate(self.conn, opts, self.env)
        approved = float((run.estimate or {}).get("worstCostUsd") or 0.0)
        limit_usd = computed.estimate["limitUsd"]
        cap = min(limit_usd, approved * APPROVED_COST_MARGIN)
        if not computed.notices:
            log.write("info", MSG_NO_TARGETS, final=True)
            sdb.finish_run(self.conn, run.id, worker_id=self.wid, status="succeeded",
                           result=empty_result(mock=mock), error=None)
            return "succeeded"
        if computed.worst_cost > cap:
            log.info(f"다시 계산한 최악 비용 ${computed.estimate['worstCostUsd']:.4f} · 승인 "
                     f"${approved:.4f} · 상한 ${limit_usd:g}")
            return fail(MSG_COST_CHANGED)

        notices = computed.notices
        state.total = len(notices)
        state.mock = mock
        state_dir = self.data_dir / "llm-batches"
        usage_path = self.data_dir / "llm-usage.jsonl"
        log.info(f"시작: 대상 {len(notices)}건 · 모드 {computed.estimate['mode']} · 모델 {MODEL}"
                 f"{' (mock)' if mock else ''} · 상한 ${cap:.4f} (최악 비용 기준)")
        pending = runner.pending_batches(state_dir, [n.id for n in notices], mock=mock)
        if pending:
            ids = ", ".join(pending)
            return fail(f"이미 제출했고 아직 수거하지 않은 배치({ids})에 같은 공고가 있다 — "
                        "CLI --resume으로 먼저 수거하세요")

        def handle(notice: Notice, outcome: Outcome) -> str:
            if mock:  # mock 결과는 DB에 쓰지 않는다 (집계·로그만) — 개발 DB 공고가 structured로 바뀌면 실제 구조화 대상에서 빠진다
                status = "structured" if outcome.ok else "failed"
                (log.info if outcome.ok else log.warning)(
                    f"[mock] {notice.source}/{notice.source_id} {notice.title[:60]}")
            else:
                status = db.apply_outcome(self.conn, notice, outcome, MODEL, publish=True)
                label = (f"failed:{outcome.reason}" if status == "failed" and outcome.reason
                         else status)
                # 실패는 warn으로 남겨 화면에서 색으로 구분되게 한다
                (log.warning if status == "failed" else log.info)(
                    f"[{label}] {notice.source}/{notice.source_id} {notice.title[:60]}")
            state.processed += 1
            state.report()
            return status

        client = self.client_factory(self.env, state_dir)
        state.report(force=True, phase="submitting" if opts.batch else "structuring")
        if opts.batch:
            return self._run_batch(run, notices, client, handle, state, log, state_dir,
                                   usage_path, fail)
        summary = runner.run_sync(notices, client, handle, mock=mock, usage_path=usage_path,
                                  progress=lambda m: log.warning(m) if "API 오류" in m else None,
                                  should_stop=state.should_stop)
        return self._finish(run, summary, state, log, fail)

    def _run_batch(self, run, notices, client, handle, state, log, state_dir, usage_path, fail):
        mock = state.mock
        if state.should_stop():  # 제출 전에는 취소할 수 있다
            return self._finish(run, Summary(), state, log, fail)
        batch_id = client.submit_batch(notices)
        runner.save_batch_state(state_dir, batch_id, notices, mock)
        state.batch_id = batch_id
        state.submitted = True
        log.info(f"배치 제출: {batch_id}")
        state.report(force=True, phase="waiting_batch")
        last_status: list[str] = []

        def on_status(message: str) -> None:
            if not last_status or last_status[-1] != message:
                last_status.append(message)
                log.info(message)

        def wait_sleep(seconds: float) -> None:
            end = self.clock() + seconds
            while True:
                if self.stop():
                    raise KeyboardInterrupt
                state.tick()
                if self.clock() >= end:
                    return
                self.sleep(min(1.0, max(0.0, end - self.clock())))

        try:
            runner.wait_for_batch(client, batch_id, poll_seconds=self.batch_poll_seconds,
                                  sleep=wait_sleep, progress=on_status)
        except BatchInterrupted:
            return fail(f"워커 종료로 중단 — 배치 {batch_id}는 제출됨, CLI --resume {batch_id}로 "
                        "결과를 수거하세요", state.partial_result())
        state.report(force=True, phase="saving")
        summary = runner.collect_batch(client, batch_id, notices, handle, mock=mock,
                                       usage_path=usage_path)
        runner.mark_batch_collected(state_dir, batch_id)
        return self._finish(run, summary, state, log, fail)

    def _finish(self, run, summary: Summary, state: _RunState, log, fail) -> str:
        cancelled = state.cancelled
        result = build_result(summary, mock=state.mock, cancelled=cancelled,
                              batch_id=state.batch_id)
        for err in summary.errors[:5]:
            log.error(f"API 오류: {err}")
        log.write("info", summary_line(result), final=True)
        if summary.aborted:
            sdb.finish_run(self.conn, run.id, worker_id=self.wid, status="failed", result=result,
                           error=MSG_ABORTED, progress=state.progress)
            return "failed"
        status = "cancelled" if cancelled else "succeeded"
        error = MSG_STOPPED if cancelled and state.stopped_by_worker else None
        sdb.finish_run(self.conn, run.id, worker_id=self.wid, status=status, result=result,
                       error=error, progress=state.progress)
        return status


class _RunState:
    """실행 1건의 진행·heartbeat·취소 상태."""

    def __init__(self, run, log: RunLogWriter, worker: StructuringWorker):
        self.run, self.log, self.w = run, log, worker
        self.processed = 0
        self.total = 0
        self.phase = "estimating"
        self.mock = False
        self.batch_id: str | None = None
        self.submitted = False
        self.cancelled = False
        self.stopped_by_worker = False
        self._last_write: float | None = None
        self._last_cancel: float | None = None
        self._cancel_seen = False
        self._noted_no_cancel = False
        self.progress: dict = {"phase": "estimating", "processed": 0, "total": 0}

    def partial_result(self) -> dict | None:
        return None

    def report(self, *, force: bool = False, phase: str | None = None) -> None:
        if phase is not None:
            self.phase = phase
        self.progress = {"phase": self.phase, "processed": self.processed, "total": self.total}
        if self.batch_id:
            self.progress["batchId"] = self.batch_id
        sdb.write_progress(self.w.conn, self.run.id, self.w.wid, self.progress)
        self._last_write = self.w.clock()

    def tick(self) -> None:
        """heartbeat 간격이 되면 쓰고, 취소 요청을 (최대 1초에 한 번) 확인한다."""
        now = self.w.clock()
        if self._last_write is None or now - self._last_write >= self.w.heartbeat_interval:
            sdb.write_progress(self.w.conn, self.run.id, self.w.wid, None)
            self._last_write = now
        if self.submitted and self._cancel_check(now) and not self._noted_no_cancel:
            self._noted_no_cancel = True
            self.log.info(MSG_BATCH_NO_CANCEL)

    def _cancel_check(self, now: float) -> bool:
        if not self._cancel_seen and (self._last_cancel is None
                                      or now - self._last_cancel >= self.w.cancel_interval):
            self._last_cancel = now
            self._cancel_seen = sdb.read_cancel(self.w.conn, self.run.id)
        return self._cancel_seen

    def should_stop(self) -> bool:
        """공고 사이(일반 호출)·배치 제출 직전에 부른다. 참이면 `cancelled`로 끝낸다."""
        self.tick()
        if self.w.stop():
            self.cancelled = self.stopped_by_worker = True
        elif self._cancel_check(self.w.clock()):
            self.cancelled = True
        return self.cancelled
