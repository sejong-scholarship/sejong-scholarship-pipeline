"""수집 실행 (라이브러리 함수).

`run_collection(source, options, progress)` 한 번이 수집 1회다. CLI(`python -m
sejong_pipeline.collect`)는 이 함수를 부르는 얇은 껍데기이고, 나중에(ADR-010) DB 작업 대기열
워커도 같은 함수를 부른다. 취소는 `options.should_cancel`로 — 요청 사이마다(10초 대기 중에도
1초 이하 간격으로) 확인하고, 참이면 지금까지 결과로 끝낸다.

흐름: 목록(`list_notices`) → 이미 아는 글은 `only_new`면 건너뜀 → 상세(`fetch_notice`) →
이전 원문과 `content_hash` 비교(new/changed/unchanged) → 저장소에 저장.
"""

from __future__ import annotations

import logging
import math
import os
import pathlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Literal

import httpx
import psycopg

from sejong_pipeline.attachments import AttachmentProcessor
from sejong_pipeline.classify import classify_notice_type
from sejong_pipeline.http_client import (
    SEJONG_HOST,
    CollectionCancelled,
    PoliteClient,
    RetryableStatusError,
    RobotsDisallowed,
)
from sejong_pipeline.sources import dreamspon
from sejong_pipeline.sources.base import Source, SourceError
from sejong_pipeline.sources.kosaf_api import (
    BASE_URL as KOSAF_BASE_URL,
)
from sejong_pipeline.sources.kosaf_api import (
    KOSAF_HOSTS,
    KOSAF_MIN_INTERVAL,
    KosafApiSource,
    get_service_key,
)
from sejong_pipeline.sources.sejong_board import BASE_URL, PAGE_SIZE, SejongBoardSource
from sejong_pipeline.store import (
    FileNoticeStore,
    NoticeStore,
    carry_over_attachments,
    detect_change,
)

log = logging.getLogger(__name__)

ATTACHMENTS_ENV = "SEJONG_ATTACHMENTS_ENABLED"
DEFAULT_DATA_DIR = pathlib.Path("data/raw")
COUNT_KEYS = ("new", "changed", "unchanged", "skipped", "failed")

# 상세 요청 중 받을 수 있는 오류 — 한 건 실패로 세고 계속한다
NOTICE_ERRORS = (httpx.HTTPError, RetryableStatusError, RobotsDisallowed, SourceError,
                 ValueError)

# 저장 중 그 글에만 해당하는 DB 오류 (잘못된 값·제약 위반). 연결 끊김 등은 포함하지 않는다.
DB_NOTICE_ERRORS = (psycopg.DataError, psycopg.IntegrityError)

EventKind = Literal["start", "info", "warning", "listed", "notice", "error", "cancelled", "finish"]


def env_flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class CollectOptions:
    since: date | None = None
    max_pages: int | None = None
    dry_run: bool = False  # 목록만 보고 상세·저장은 하지 않는다
    only_new: bool = False  # 이미 저장한 글은 상세를 다시 받지 않는다 (변경 감지 생략)
    attachments_enabled: bool | None = None  # None이면 환경변수 SEJONG_ATTACHMENTS_ENABLED
    should_cancel: Callable[[], bool] | None = None
    data_dir: pathlib.Path = DEFAULT_DATA_DIR
    client: PoliteClient | None = None  # 테스트용 주입. 없으면 make_client()
    store: NoticeStore | None = None  # 없으면 FileNoticeStore(data_dir)
    service_key: str | None = None  # 인증키가 필요한 출처용. 없으면 환경변수 (os.environ은 바꾸지 않는다)
    source_enabled: bool | None = None  # 스위치가 있는 출처용. None이면 환경변수 `spec.enabled_env`


@dataclass
class ProgressEvent:
    kind: EventKind
    message: str
    source_id: str | None = None
    status: str | None = None


@dataclass
class RunResult:
    source: str
    started_at: datetime
    finished_at: datetime | None = None
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNT_KEYS, 0))
    errors: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    attachments_enabled: bool = False
    listed: int = 0
    cancelled: bool = False
    dry_run: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["started_at"] = self.started_at.isoformat()
        d["finished_at"] = self.finished_at.isoformat() if self.finished_at else None
        return d


@dataclass(frozen=True)
class SourceSpec:
    """출처 레지스트리 항목. `build(client, attachments_enabled)`가 출처 객체를 만든다."""

    label: str
    url: str
    build: Callable[[PoliteClient, bool], Source]
    hosts: frozenset[str] = frozenset({SEJONG_HOST})  # 요청을 허용할 호스트
    min_interval: float | None = None  # None이면 PoliteClient 기본(세종대 10초)
    attachments: bool = True  # 첨부파일을 받는 출처인가 (API 출처는 아니다)
    needs_key: bool = False  # `build`가 세 번째 인자로 인증키(`CollectOptions.service_key`)를 받는다
    enabled_env: str | None = None  # 있으면 이 환경변수가 true일 때만 요청한다 (기본 꺼짐)
    file_only: bool = False  # 후보 확인용 출처 — DB notices에 쓰지 않는다


def _build_sejong_board(client: PoliteClient, attachments_enabled: bool) -> Source:
    return SejongBoardSource(client, AttachmentProcessor(client, enabled=attachments_enabled))


def _build_kosaf_api(client: PoliteClient, attachments_enabled: bool,
                     service_key: str | None = None) -> Source:
    return KosafApiSource(client, service_key or get_service_key())


# 출처 키 → 사양. 테스트는 네트워크 없는 가짜 출처를 여기에 등록한다 (monkeypatch.setitem).
SOURCES: dict[str, SourceSpec] = {
    "sejong-board": SourceSpec("세종대 장학 게시판", BASE_URL, _build_sejong_board),
    "kosaf-api": SourceSpec("한국장학재단 학자금지원정보 API", KOSAF_BASE_URL, _build_kosaf_api,
                            hosts=KOSAF_HOSTS, min_interval=KOSAF_MIN_INTERVAL, attachments=False,
                            needs_key=True),
    "dreamspon": SourceSpec("드림스폰 (새 장학금 후보)", dreamspon.BASE_URL,
                            lambda client, attachments: dreamspon.DreamsponSource(client),
                            hosts=frozenset({dreamspon.HOST}),
                            min_interval=dreamspon.MIN_INTERVAL, attachments=False,
                            enabled_env=dreamspon.ENABLED_ENV, file_only=True),
}


def make_client(options: CollectOptions) -> PoliteClient:
    """세종대 호스트만, 요청 간격 10초 이상, 요청 로그는 `<data_dir>/requests.log`."""
    return PoliteClient(allowed_hosts={SEJONG_HOST},
                        request_log=pathlib.Path(options.data_dir) / "requests.log")


def make_client_for(options: CollectOptions, spec: SourceSpec) -> PoliteClient:
    """출처 사양의 호스트만, 호스트당 `spec.min_interval`초 이상 (한국장학재단 API는 0.5초)."""
    if spec.min_interval is None:
        return make_client(options)
    return PoliteClient(allowed_hosts=set(spec.hosts), min_intervals=dict.fromkeys(
        spec.hosts, spec.min_interval), default_interval=spec.min_interval,
        request_log=pathlib.Path(options.data_dir) / "requests.log")


def _check_allowed(spec: SourceSpec, options: CollectOptions) -> None:
    if spec.enabled_env is not None:
        enabled = (options.source_enabled if options.source_enabled is not None
                   else env_flag(os.environ.get(spec.enabled_env)))
        if not enabled:
            raise SourceError(f"{spec.label} 수집이 꺼져 있다 — 켜려면 {spec.enabled_env}=true")
    if spec.file_only and options.store is not None \
            and not isinstance(options.store, FileNoticeStore):
        raise SourceError(f"{spec.label}은 파일로만 저장한다 (--store file)")


def estimate_message(*, max_pages: int | None, interval: float) -> str:
    if max_pages is None:
        return (f"요청당 {interval:.0f}초 · 페이지 수 미정 (--since 2019-01-01 전체 백필은 "
                "요청 약 350건, 약 1시간)")
    requests = 1 + max_pages * (1 + PAGE_SIZE)  # robots.txt + 목록 + 상세(공지 고정글 제외)
    minutes = math.ceil(requests * interval / 60)
    return f"요청당 {interval:.0f}초 · 최대 약 {minutes}분 (요청 최대 {requests}건, 첨부 제외)"


def run_collection(source: str, options: CollectOptions,
                   progress: Callable[[ProgressEvent], None] | None = None) -> RunResult:
    if source not in SOURCES:
        raise ValueError(f"알 수 없는 출처: {source} (가능: {', '.join(SOURCES)})")
    emit = progress or (lambda event: None)
    attachments = (options.attachments_enabled if options.attachments_enabled is not None
                   else env_flag(os.environ.get(ATTACHMENTS_ENV)))
    attachments = attachments and SOURCES[source].attachments
    result = RunResult(source=source, started_at=datetime.now(UTC),
                       attachments_enabled=attachments, dry_run=options.dry_run)
    spec = SOURCES[source]
    own_client = options.client is None
    client = make_client_for(options, spec) if own_client else options.client
    client.should_cancel = options.should_cancel
    store = options.store or FileNoticeStore(pathlib.Path(options.data_dir))
    try:
        _check_allowed(spec, options)
        src = (spec.build(client, attachments, options.service_key) if spec.needs_key
               else spec.build(client, attachments))
    except SourceError as e:  # 인증키 없음 등 — 이번 실행만 실패로 끝낸다
        if own_client:
            client.close()
        result.errors.append({"source_id": None, "url": None, "error": f"설정 오류 — {e}"})
        emit(ProgressEvent("error", f"설정 오류: {e}"))
        result.finished_at = datetime.now(UTC)
        emit(ProgressEvent("finish", " · ".join(f"{k} 0" for k in COUNT_KEYS) + " (목록 0건)"))
        return result

    host = min(spec.hosts)
    interval = client.interval_for(host)
    sejong = SEJONG_HOST in spec.hosts
    emit(ProgressEvent("start", "\n".join([
        f"대상: {spec.label} ({spec.url})",
        (f"범위: since={options.since or '처음부터'} · max_pages={options.max_pages or '제한 없음'}"
        f"{' · 목록만(dry-run)' if options.dry_run else ''}"
        f"{' · 새 글만' if options.only_new else ''}"),
        (f"요청 간격: {interval:.0f}초 이상 (robots.txt Crawl-delay가 더 크면 그 값) · "
         + estimate_message(max_pages=options.max_pages, interval=interval)) if sejong else
        f"요청 간격: 호스트당 {interval:g}초 이상 · 허용 호스트 {', '.join(sorted(spec.hosts))}",
        f"첨부파일 수집: {'켜짐' if attachments else '꺼짐'}",
    ])))
    if attachments:
        msg = ("첨부파일 수집이 켜져 있다 — robots.txt 금지 경로(ADR-009). 학교 서면 허가 전에는 "
               "운영 환경에서 켜지 않는다. 로컬 개발은 지도교수 승인 범위에서만.")
        result.warnings.append(msg)
        emit(ProgressEvent("warning", msg))

    known = store.known_ids(src.source_type) if options.only_new else set()
    try:
        for ref in src.list_notices(since=options.since, max_pages=options.max_pages):
            if options.should_cancel is not None and options.should_cancel():
                raise CollectionCancelled("취소 요청")
            result.listed += 1
            label = f"{ref.source_id} {ref.posted_at or '?'} {ref.title}"
            if options.dry_run:
                emit(ProgressEvent("listed", f"[목록] {label}", ref.source_id))
                continue
            if ref.source_id in known:
                result.counts["skipped"] += 1
                emit(ProgressEvent("notice", f"[skipped] {label}", ref.source_id, "skipped"))
                continue
            try:
                notice = src.fetch_notice(ref)
            except NOTICE_ERRORS as e:
                result.counts["failed"] += 1
                result.errors.append({"source_id": ref.source_id, "url": ref.url,
                                      "error": f"{type(e).__name__}: {e}"})
                emit(ProgressEvent("error", f"[failed] {label} — {e}", ref.source_id, "failed"))
                continue
            notice.strip_nul()  # PostgreSQL text는 NUL을 못 담는다 (해시도 정리한 값 기준)
            previous = store.get(notice.source_type, notice.source_id)
            notice = carry_over_attachments(previous, notice)
            change = detect_change(previous, notice)
            try:
                if change == "unchanged":
                    store.touch(notice.source_type, notice.source_id, notice.fetched_at)
                else:  # 집계는 저장소가 실제로 한 일 기준 (파일 저장소는 None → 호출자 판단)
                    change = store.save(
                        notice, change=change,
                        notice_type=notice.notice_type or classify_notice_type(notice.title)
                    ) or change
            except DB_NOTICE_ERRORS as e:  # 그 글 하나만 실패 — 연결 오류(OperationalError)는 전파
                result.counts["failed"] += 1
                result.errors.append({"source_id": ref.source_id, "url": ref.url,
                                      "error": f"{type(e).__name__}: {" ".join(str(e).split())}"})
                emit(ProgressEvent("error", f"[failed] {label} — {type(e).__name__}",
                                   ref.source_id, "failed"))
                continue
            result.counts[change] += 1
            emit(ProgressEvent("notice", f"[{change}] {label}", ref.source_id, change))
    except CollectionCancelled:
        result.cancelled = True
        emit(ProgressEvent("cancelled", "취소 요청 — 지금까지 결과로 끝낸다"))
    except (httpx.HTTPError, RetryableStatusError, RobotsDisallowed, SourceError) as e:
        # 목록 페이지 자체를 못 받음: 이번 실행만 멈추고 기존 데이터는 그대로 둔다
        result.errors.append({"source_id": None, "url": None,
                              "error": f"목록 요청 실패 — {type(e).__name__}: {e}"})
        emit(ProgressEvent("error", f"목록 요청 실패: {e}"))
    finally:
        if own_client:
            client.close()

    for note in getattr(src, "notes", []):
        emit(ProgressEvent("info", note))
    for msg in getattr(src, "warnings", []):
        result.warnings.append(msg)
        emit(ProgressEvent("warning", msg))
    if result.listed == 0 and not result.cancelled and not result.errors:
        msg = "목록 0건 — 사이트 구조가 바뀌었을 수 있다. 기존 데이터는 그대로 둔다 (PRD-001)."
        result.warnings.append(msg)
        emit(ProgressEvent("warning", msg))
    result.finished_at = datetime.now(UTC)
    if not options.dry_run:
        store.record_run(result.to_dict())
    c = result.counts
    emit(ProgressEvent("finish", " · ".join(f"{k} {c[k]}" for k in COUNT_KEYS)
                       + f" (목록 {result.listed}건)"))
    return result
