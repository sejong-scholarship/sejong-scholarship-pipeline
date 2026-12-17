"""한국장학재단 학자금지원정보 API 출처 (공공데이터포털 15028252, `api.odcloud.kr`).

데이터셋은 월별 버전마다 경로가 다르다 (`/15028252/v1/uddi:…`). Swagger 문서
(`infuser.odcloud.kr/oas/docs?namespace=15028252/v1`)의 경로별 `summary` 끝 날짜
(`…_20261110`)가 가장 늦은 경로를 최신 버전으로 쓴다 (`latest_endpoint`).

인증키는 환경변수 `DATA_GO_KR_SERVICE_KEY`에서만 읽고 `Authorization: Infuser <키>` 헤더로
보낸다 — URL에도 로그에도 넣지 않는다. 그래도 로그·예외 메시지로 새지 않도록 `mask_secret`을 거친다.

행 → `RawNotice` 규칙은 docs `tech/erd/tables.md`(notices)·`data-sources.md`를 따른다.
재단이 손으로 모은 자료라 원문 공고가 아니다 (근거 `source_field`는 컬럼명).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from urllib.parse import quote, unquote

import httpx

from sejong_pipeline.http_client import HostNotAllowed, PoliteClient, RetryableStatusError
from sejong_pipeline.sources.base import NoticeRef, RawNotice, SourceError

log = logging.getLogger(__name__)

SOURCE_TYPE = "kosaf_api"
API_HOST = "api.odcloud.kr"
SWAGGER_HOST = "infuser.odcloud.kr"
KOSAF_HOSTS = frozenset({API_HOST, SWAGGER_HOST})
KOSAF_MIN_INTERVAL = 0.5  # 호스트당 요청 간격(초) 하한
BASE_URL = "https://api.odcloud.kr/api"
DATASET = "15028252"
SWAGGER_URL = f"https://{SWAGGER_HOST}/oas/docs?namespace={DATASET}/v1"
KEY_ENV = "DATA_GO_KR_SERVICE_KEY"
PER_PAGE = 500
MAX_PAGES = 100  # 무한 반복 방지 (500 × 100 = 5만 행)

# 행 번호는 월별 버전마다 바뀌어 본문에 넣으면 매달 `changed`로 잡힌다 → 제외
EXCLUDED_COLUMNS = frozenset({"번호"})

_SUMMARY_YMD = re.compile(r"(\d{4})(\d{2})(\d{2})\s*$")
_SUMMARY_MDY = re.compile(r"(\d{2})/(\d{2})/(\d{4})\s*$")  # 2021-10 버전만 '10/12/2021' 꼴
_KEY_PARAM = re.compile(r"(?i)(servicekey=)[^&\s]+")
_INFUSER = re.compile(r"(?i)(Infuser\s+)\S+")


class KosafApiError(SourceError):
    pass


def mask_secret(text: str, key: str | None = None) -> str:
    """로그·예외에 들어갈 문자열에서 인증키를 가린다 (키 값 자체, URL 인코딩 꼴, `serviceKey=`)."""
    out = _INFUSER.sub(r"\1***", _KEY_PARAM.sub(r"\1***", text))
    for secret in {key, quote(key, safe="") if key else None, unquote(key) if key else None}:
        if secret:
            out = out.replace(secret, "***")
    return out


def get_service_key(env: dict[str, str] | None = None) -> str:
    key = (os.environ if env is None else env).get(KEY_ENV, "").strip()
    if not key:
        raise KosafApiError(f"인증키 환경변수 {KEY_ENV}가 없다 — .env.example 참고 "
                            "(공공데이터포털 일반 인증키)")
    return unquote(key) if "%" in key else key  # 포털의 '인코딩' 키를 붙여 넣은 경우


def summary_date(summary: str) -> date | None:
    """Swagger 경로 `summary` 끝의 버전 날짜 (`…_20261110` 또는 `…_10/12/2021`)."""
    try:
        if m := _SUMMARY_YMD.search(summary):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := _SUMMARY_MDY.search(summary):
            return date(int(m[3]), int(m[1]), int(m[2]))
    except ValueError:
        pass
    return None


def latest_endpoint(swagger: dict) -> tuple[str, date]:
    """Swagger 문서에서 `summary` 날짜가 가장 늦은 `GET` 경로와 그 날짜. 같으면 문서에서 뒤쪽."""
    best: tuple[date, int, str] | None = None
    for i, (path, ops) in enumerate((swagger.get("paths") or {}).items()):
        get = (ops or {}).get("get") or {}
        when = summary_date(str(get.get("summary", "")))
        if when is not None and (best is None or (when, i) >= best[:2]):
            best = (when, i, path)
    if best is None:
        raise KosafApiError("Swagger 문서에서 버전 날짜가 있는 API 경로를 찾지 못했다")
    return best[2], best[0]


def source_id_for(org: str, product: str) -> str:
    return hashlib.sha1(f"{org}|{product}".encode()).hexdigest()[:16]


def is_target(row: dict) -> bool:
    """4년제 대학생 대상: 대학구분에 '4년제'가 있다 ('해당없음'·'2~3년제' 등은 제외)."""
    return "4년제" in _text(row.get("대학구분"))


def _is_loan_product(row: dict) -> bool:
    """학자금 대출·이자지원 등 장학금이 아닌 행. 실제 데이터의 상품구분은 '장학금' 또는 '학자금'."""
    kind = _text(row.get("상품구분"))
    return "학자금" in kind or "대출" in kind


def _text(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(_text(value)[:10])
    except ValueError:
        return None


def row_to_notice(row: dict, *, fetched_at: datetime | None = None) -> RawNotice:
    org, product = _text(row.get("운영기관명")), _text(row.get("상품명"))
    if not (org and product):
        raise ValueError("운영기관명·상품명이 없는 행")
    lines = [f"{k}: {t}" for k, v in row.items()
             if k not in EXCLUDED_COLUMNS and (t := _text(v))]
    target = is_target(row)
    return RawNotice(
        source_type=SOURCE_TYPE, source_id=source_id_for(org, product),
        url=_text(row.get("홈페이지 주소")), title=product, department=org,
        posted_at=_parse_date(row.get("모집시작일")), body_text="\n".join(lines),
        fetched_at=fetched_at,
        notice_type="other" if _is_loan_product(row) else "application",
        hidden_reason=None if target else "not_target",
    )


def _dup_rank(row: dict) -> tuple:
    """같은 (운영기관명, 상품명) 중복 행 중 쓸 행의 순위 (작을수록 우선) — 입력 순서와 무관하게
    결정적이다: 모집시작일이 늦을수록(없으면 가장 뒤), 같으면 본문 문자열이 앞설수록."""
    start = _parse_date(row.get("모집시작일"))
    return (start is None, -(start.toordinal() if start else 0), row_to_notice(row).body_text)


class KosafApiSource:
    """`list_notices()`가 API를 끝까지 읽어 행마다 `NoticeRef`를 내고, `fetch_notice()`는 이미 받은
    행으로 `RawNotice`를 만든다 (행마다 따로 요청하지 않는다)."""

    source_type = SOURCE_TYPE

    def __init__(self, client: PoliteClient, key: str, *, per_page: int = PER_PAGE):
        self.client, self._key, self.per_page = client, key, per_page
        self.endpoint: str | None = None
        self.version: date | None = None
        self.notes: list[str] = []
        self.warnings: list[str] = []
        self.total = 0
        self.targets = 0
        self._rows: dict[str, dict] = {}

    # ---------- 요청 ----------

    def _get_json(self, url: str, *, auth: bool) -> dict:
        headers = {"Authorization": f"Infuser {self._key}", "Accept": "application/json"} \
            if auth else {"Accept": "application/json"}
        try:
            data = self.client.get(url, headers=headers).json()
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            hint = f" — {KEY_ENV}를 확인한다" if code in (401, 403) else ""
            raise KosafApiError(mask_secret(f"HTTP {code} {url}{hint}", self._key)) from None
        except (httpx.HTTPError, RetryableStatusError) as e:
            raise KosafApiError(mask_secret(f"{type(e).__name__}: {e}", self._key)) from None
        except HostNotAllowed as e:  # ValueError의 하위 — JSON 오류보다 먼저 잡는다
            raise KosafApiError(mask_secret(str(e), self._key)) from None
        except ValueError:
            raise KosafApiError(f"JSON이 아닌 응답: {url}") from None
        if not isinstance(data, dict):
            raise KosafApiError(f"예상하지 못한 응답 형식: {url}")
        return data

    def resolve_endpoint(self) -> str:
        path, when = latest_endpoint(self._get_json(SWAGGER_URL, auth=False))
        self.endpoint, self.version = f"{BASE_URL}{path}", when
        return self.endpoint

    def _pages(self, max_pages: int | None) -> Iterator[list[dict]]:
        endpoint = self.endpoint or self.resolve_endpoint()
        limit = min(max_pages or MAX_PAGES, MAX_PAGES)
        seen = 0
        capped = False
        for page in range(1, limit + 1):
            data = self._get_json(f"{endpoint}?page={page}&perPage={self.per_page}", auth=True)
            rows = data.get("data")
            if not isinstance(rows, list):
                raise KosafApiError(f"응답에 data 배열이 없다 (page {page})")
            if not rows:
                return
            yield rows
            seen += len(rows)
            total = data.get("totalCount")
            if isinstance(total, int) and seen >= total:
                return
            capped = page == limit and (max_pages is None or max_pages > MAX_PAGES)
        if capped:
            self.warnings.append(f"페이지 상한({MAX_PAGES}쪽)에 닿아 이후 행은 읽지 않았다 — "
                                 "결과가 잘렸다")

    # ---------- Source 인터페이스 ----------

    def list_notices(self, *, since: date | None = None,
                     max_pages: int | None = None) -> Iterable[NoticeRef]:
        duplicates = invalid = 0
        chosen: dict[str, tuple[tuple, dict]] = {}
        for rows in self._pages(max_pages):
            for row in rows:
                if not isinstance(row, dict):
                    invalid += 1
                    continue
                org, product = _text(row.get("운영기관명")), _text(row.get("상품명"))
                if not (org and product):
                    invalid += 1
                    continue
                sid = source_id_for(org, product)
                if sid in chosen:
                    duplicates += 1
                if sid not in chosen or _dup_rank(row) < chosen[sid][0]:
                    chosen[sid] = (_dup_rank(row), row)
        for sid, (_, row) in chosen.items():
            posted = _parse_date(row.get("모집시작일"))
            if since is not None and posted is not None and posted < since:
                continue
            self._rows[sid] = row
            self.total += 1
            self.targets += is_target(row)
            yield NoticeRef(SOURCE_TYPE, sid, _text(row.get("홈페이지 주소")),
                            _text(row.get("상품명")), _text(row.get("운영기관명")), posted)
        self.notes.append(f"버전 {self.version} · {self.endpoint.removeprefix(BASE_URL)}")
        self.notes.append(f"행 {self.total}건 중 4년제 대학생 대상 {self.targets}건 "
                          f"(나머지는 저장하되 hidden/not_target)")
        if duplicates:
            self.notes.append(f"같은 운영기관명·상품명 중복 {duplicates}행은 모집시작일이 가장 늦은 "
                              "행(같으면 본문 정렬 첫 행)만 썼다")
        if invalid:
            self.notes.append(f"운영기관명·상품명이 없는 {invalid}행은 건너뛰었다")

    def fetch_notice(self, ref: NoticeRef) -> RawNotice:
        notice = row_to_notice(self._rows[ref.source_id])
        notice.fetched_at = datetime.now().astimezone()
        return notice
