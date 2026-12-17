"""한국장학재단 API 출처: 최신 버전 선택, 행 파싱, 페이지 수집, 요청 간격, 인증키 마스킹.

실제 네트워크 없음 — Swagger·행은 `tests/fixtures/kosaf_api/`의 JSON, 요청은 `httpx.MockTransport`.
"""

import itertools
import json
import pathlib
from datetime import date

import httpx
import pytest

from sejong_pipeline import collect
from sejong_pipeline.collect import CollectOptions, run_collection
from sejong_pipeline.http_client import PoliteClient
from sejong_pipeline.sources import kosaf_api
from sejong_pipeline.sources.kosaf_api import (
    KosafApiError,
    KosafApiSource,
    is_target,
    latest_endpoint,
    mask_secret,
    row_to_notice,
    source_id_for,
    summary_date,
)

FIX = pathlib.Path(__file__).parents[1] / "fixtures/kosaf_api"
SWAGGER = json.loads((FIX / "swagger.json").read_text(encoding="utf-8"))
PAYLOAD = json.loads((FIX / "rows.json").read_text(encoding="utf-8"))
KEY = "FAKE" + "KEY+" + "abc/12=="  # 가짜 값 (소스 텍스트에 키 꼴을 두지 않으려 쪼갠다)
LATEST = "/15028252/v1/uddi:5f7d9941-264f-4e3b-be06-94e9e863a54e"


class FakeOdcloud:
    """swagger·데이터 엔드포인트를 흉내 낸다. 요청마다 (호스트, 경로+쿼리, 헤더)를 남긴다."""

    def __init__(self, rows=None, status=200, per_page_cap=None):
        self.rows = PAYLOAD["data"] if rows is None else rows
        self.status = status
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = 0.0

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "infuser.odcloud.kr":
            return httpx.Response(200, json=SWAGGER)
        if self.status != 200:
            return httpx.Response(self.status, json={"msg": "error"})
        assert req.url.path == "/api" + LATEST  # 최신 버전 경로만 부른다
        page, per = int(req.url.params["page"]), int(req.url.params["perPage"])
        chunk = self.rows[(page - 1) * per: page * per]
        return httpx.Response(200, json={"page": page, "perPage": per, "totalCount": len(self.rows),
                                         "currentCount": len(chunk), "data": chunk})

    def client(self) -> PoliteClient:
        def sleep(s):
            self.sleeps.append(s)
            self.now += s

        return PoliteClient(
            transport=httpx.MockTransport(self.handler), allowed_hosts=set(kosaf_api.KOSAF_HOSTS),
            min_intervals=dict.fromkeys(kosaf_api.KOSAF_HOSTS, 0.5), default_interval=0.5,
            clock=lambda: self.now, wall=lambda: 1_000_000 + self.now, sleep=sleep)

    def data_requests(self):
        return [r for r in self.requests if r.url.path.startswith("/api/")]


@pytest.fixture
def odcloud():
    return FakeOdcloud()


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", KEY)


# ---------- 최신 버전 선택 ----------

def test_summary_date_formats():
    assert summary_date("한국장학재단_학자금지원정보(대학생)_20261110") == date(2026, 11, 10)
    assert summary_date("한국장학재단_학자금지원정보_10/12/2021") == date(2021, 10, 12)
    assert summary_date("날짜 없는 요약") is None
    assert summary_date("제목_20261340") is None  # 13월 34일


def test_latest_endpoint_picks_newest_summary_date_not_document_order():
    # 픽스처는 최신(20261110)을 문서 맨 앞에 두었다 — 순서가 아니라 날짜로 고른다
    path, when = latest_endpoint(SWAGGER)
    assert path == LATEST and when == date(2026, 11, 10)
    # 'MM/DD/YYYY' 꼴이 문자열로는 더 커 보여도(10/12/2021 > 2026…) 날짜로 비교한다
    assert list(SWAGGER["paths"]).index(LATEST) == 0


def test_latest_endpoint_errors_without_dated_paths():
    with pytest.raises(KosafApiError):
        latest_endpoint({"paths": {"/a": {"get": {"summary": "날짜 없음"}}}})
    with pytest.raises(KosafApiError):
        latest_endpoint({})


# ---------- 행 → RawNotice ----------

def test_source_id_is_sha1_prefix_of_org_and_product():
    import hashlib

    assert source_id_for("광주남구장학회", "행복나눔 장학생") == \
        hashlib.sha1("광주남구장학회|행복나눔 장학생".encode()).hexdigest()[:16]
    assert len(source_id_for("a", "b")) == 16


def test_row_to_notice_maps_columns():
    n = row_to_notice(PAYLOAD["data"][0])
    assert n.source_type == "kosaf_api" and n.source_id == source_id_for("광주남구장학회",
                                                                        "행복나눔 장학생")
    assert n.title == "행복나눔 장학생" and n.department == "광주남구장학회"
    assert n.url == "https://namgu.example.invalid" and n.posted_at == date(2026, 9, 14)
    assert n.notice_type == "application" and n.hidden_reason is None
    lines = n.body_text.splitlines()
    assert "학자금유형구분: 지역연고" in lines and "대학구분: 4년제(5~6년제포함)" in lines
    assert "모집종료일: 2026-10-02" in lines
    assert not any(line.startswith("특정자격") for line in lines)  # 빈 값 제외
    assert not any(line.startswith("번호") for line in lines)  # 버전마다 바뀌는 행 번호 제외
    assert n.attachments == []


def test_row_target_and_loan_rules():
    rows = PAYLOAD["data"]
    assert is_target(rows[0]) and not is_target(rows[1]) and not is_target(rows[2])
    assert row_to_notice(rows[1]).hidden_reason == "not_target"
    assert row_to_notice(rows[2]).hidden_reason == "not_target"  # 대학구분 해당없음
    loan = row_to_notice(rows[3])
    assert loan.notice_type == "other" and loan.hidden_reason is None  # 대상이지만 대출 → other
    assert loan.posted_at is None  # 빈 모집시작일


def test_row_number_change_does_not_change_hash():
    a = dict(PAYLOAD["data"][0])
    b = {**a, "번호": 999}
    assert row_to_notice(a).content_hash == row_to_notice(b).content_hash
    assert row_to_notice({**a, "지원내역 상세내용": "○ 200만원"}).content_hash \
        != row_to_notice(a).content_hash


def test_row_without_identity_is_rejected():
    with pytest.raises(ValueError):
        row_to_notice({"운영기관명": "", "상품명": "x"})


# ---------- 수집 ----------

def test_list_reads_all_pages_with_header_auth_and_polite_interval(odcloud):
    src = KosafApiSource(odcloud.client(), KEY, per_page=2)
    refs = list(src.list_notices())
    # 중복 (운영기관명, 상품명) 행은 첫 행만
    assert [r.title for r in refs] == ["행복나눔 장학생", "2~3년제 전용 장학금", "대상 구분 없음",
                                      "학자금 대출 상품"]
    data = odcloud.data_requests()
    assert [r.url.params["page"] for r in data] == ["1", "2", "3"]  # 5행 / perPage 2
    assert src.total == 4 and src.targets == 2
    assert src.version == date(2026, 11, 10)
    assert any("중복 1행" in n for n in src.notes)
    # 키는 헤더로만 — URL·요청 로그에 없다
    assert all(KEY not in str(r.url) and "FAKEKEY" not in str(r.url) for r in odcloud.requests)
    assert all(r.headers["authorization"] == f"Infuser {KEY}" for r in data)
    assert "authorization" not in odcloud.requests[0].headers  # robots/swagger에는 안 보냄
    # 같은 호스트(api.odcloud.kr)로 가는 연속 요청 사이에 0.5초 이상
    assert odcloud.sleeps and all(s >= 0.5 - 1e-9 for s in odcloud.sleeps)
    assert sum(odcloud.sleeps) >= 0.5 * (len(data) - 1)


def test_max_pages_and_since(odcloud):
    src = KosafApiSource(odcloud.client(), KEY, per_page=2)
    assert len(list(src.list_notices(max_pages=1))) == 2
    assert len(odcloud.data_requests()) == 1
    src = KosafApiSource(odcloud.client(), KEY, per_page=10)
    refs = list(src.list_notices(since=date(2026, 8, 15)))
    assert [r.title for r in refs] == ["행복나눔 장학생", "학자금 대출 상품"]  # 빈 날짜는 거르지 않음


def test_fetch_notice_uses_listed_row_without_more_requests(odcloud):
    src = KosafApiSource(odcloud.client(), KEY)
    refs = list(src.list_notices())
    before = len(odcloud.requests)
    n = src.fetch_notice(refs[0])
    assert len(odcloud.requests) == before and n.fetched_at is not None


def test_run_collection_dry_run_lists_without_storing(odcloud, tmp_path):
    events = []
    result = run_collection("kosaf-api", CollectOptions(
        data_dir=tmp_path, client=odcloud.client(), dry_run=True, attachments_enabled=True),
        progress=events.append)  # API 출처는 첨부 스위치가 켜져 있어도 첨부를 받지 않는다
    assert result.listed == 4 and result.dry_run and not result.errors
    assert result.attachments_enabled is False and not result.warnings
    assert not (tmp_path / "kosaf_api").exists() and not (tmp_path / "runs").exists()
    info = [e.message for e in events if e.kind == "info"]
    assert any("4년제 대학생 대상 2건" in m for m in info) and any("20261110" in m.replace("-", "")
                                                                  for m in info)


def test_run_collection_saves_to_file_store_with_classification(odcloud, tmp_path):
    result = run_collection("kosaf-api", CollectOptions(data_dir=tmp_path, client=odcloud.client()))
    assert result.counts == {"new": 4, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    saved = json.loads((tmp_path / "kosaf_api" / f"{source_id_for('예시은행', '학자금 대출 상품')}"
                        ".json").read_text(encoding="utf-8"))
    assert saved["notice_type"] == "other"
    second = run_collection("kosaf-api", CollectOptions(data_dir=tmp_path,
                                                        client=odcloud.client()))
    assert second.counts["unchanged"] == 4 and second.counts["new"] == 0


def test_spec_client_allows_only_odcloud_hosts_with_half_second_interval(tmp_path):
    spec = collect.SOURCES["kosaf-api"]
    with collect.make_client_for(CollectOptions(data_dir=tmp_path), spec) as client:
        assert client.allowed_hosts == {"api.odcloud.kr", "infuser.odcloud.kr"}
        assert client.interval_for("api.odcloud.kr") == 0.5
        assert client.interval_for("infuser.odcloud.kr") == 0.5
        with pytest.raises(Exception, match="허용하지 않은 호스트"):
            client.get("https://www.sejong.ac.kr/")  # 세종대는 이 출처 클라이언트로 못 부른다


# ---------- 인증키 ----------

def test_mask_secret_variants():
    url = f"https://api.odcloud.kr/api/x?page=1&serviceKey={KEY}&perPage=3"
    masked = mask_secret(url, KEY)
    assert "FAKEKEY" not in masked and "serviceKey=***" in masked and "perPage=3" in masked
    from urllib.parse import quote

    assert KEY not in mask_secret(f"GET /?k={quote(KEY, safe='')}", KEY)
    assert "abc123" not in mask_secret("Authorization: Infuser abc123", KEY)


def test_missing_key_is_a_clean_failure_not_a_traceback(monkeypatch, tmp_path):
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY")
    events = []
    result = run_collection("kosaf-api", CollectOptions(data_dir=tmp_path),
                            progress=events.append)
    assert result.listed == 0 and result.counts["failed"] == 0
    assert result.errors and result.errors[0]["source_id"] is None  # 워커가 failed로 기록
    assert "DATA_GO_KR_SERVICE_KEY" in result.errors[0]["error"]
    assert events[-1].kind == "finish"


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_errors_never_leak_the_key(status, caplog, tmp_path):
    fake = FakeOdcloud(status=status)
    with caplog.at_level("DEBUG"):
        client = fake.client()
        client.max_retries = 0
        events = []
        result = run_collection("kosaf-api", CollectOptions(data_dir=tmp_path, client=client),
                                progress=events.append)
    assert result.errors and result.errors[0]["source_id"] is None
    log_file = tmp_path / "requests.log"
    everything = "\n".join([json.dumps(result.errors, ensure_ascii=False), caplog.text,
                            " ".join(e.message for e in events),
                            log_file.read_text() if log_file.exists() else ""])
    assert "FAKEKEY" not in everything and KEY not in everything
    if status in (401, 403):
        assert "DATA_GO_KR_SERVICE_KEY" in result.errors[0]["error"]


def test_exception_message_masks_key_even_if_server_echoes_it():
    class Echo(FakeOdcloud):
        def handler(self, req):
            if req.url.path.startswith("/api/"):
                raise httpx.ConnectError(f"boom serviceKey={KEY} Infuser {KEY}", request=req)
            return super().handler(req)

    fake = Echo()
    src = KosafApiSource(fake.client(), KEY)
    with pytest.raises(KosafApiError) as exc:
        list(src.list_notices())
    assert KEY not in str(exc.value) and "FAKEKEY" not in str(exc.value)


def test_get_service_key_unquotes_portal_encoded_key():
    assert kosaf_api.get_service_key({"DATA_GO_KR_SERVICE_KEY": "ab%2Bc%2F"}) == "ab+c/"
    with pytest.raises(KosafApiError):
        kosaf_api.get_service_key({})


# ---------- 중복 행 선택 (결정적) ----------

def _dup(start, extra="", url="https://x.invalid"):
    return {"운영기관명": "중복재단", "상품명": "중복 상품", "상품구분": "장학금",
            "대학구분": "4년제", "홈페이지 주소": url, "모집시작일": start, "비고": extra}


def _chosen(rows, tmp_path=None):
    fake = FakeOdcloud(rows=rows)
    src = KosafApiSource(fake.client(), KEY, per_page=2)
    refs = list(src.list_notices())
    assert len(refs) == 1
    n = src.fetch_notice(refs[0])
    return n.url, n.content_hash, any("중복" in x for x in src.notes)


def test_duplicate_rows_pick_latest_start_date_regardless_of_order():
    rows = [_dup("2026-03-01", url="https://old.invalid"), _dup("2026-09-01", url="https://new.invalid"),
            _dup("", url="https://none.invalid")]
    results = {_chosen(list(p))[:2] for p in itertools.permutations(rows)}
    assert len(results) == 1 and results.pop()[0] == "https://new.invalid"
    assert _chosen(rows)[2] is True


def test_duplicate_rows_with_same_start_date_pick_first_body_in_sort_order():
    rows = [_dup("2026-09-01", extra="나", url="https://b.invalid"),
            _dup("2026-09-01", extra="가", url="https://a.invalid"),
            _dup("2026-09-01", extra="다", url="https://c.invalid")]
    results = {_chosen(list(p))[:2] for p in itertools.permutations(rows)}
    assert len(results) == 1 and results.pop()[0] == "https://a.invalid"


# ---------- 상한·호스트 오류 ----------

def test_page_cap_is_reported_as_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(kosaf_api, "MAX_PAGES", 1)
    rows = [dict(_dup("2026-09-01"), 상품명=f"상품{i}") for i in range(5)]
    fake = FakeOdcloud(rows=rows)
    spec = collect.SOURCES["kosaf-api"]
    monkeypatch.setitem(collect.SOURCES, "kosaf-api", collect.SourceSpec(
        spec.label, spec.url, lambda client, att, *a: KosafApiSource(client, KEY, per_page=2),
        hosts=spec.hosts, min_interval=spec.min_interval, attachments=False))
    events = []
    result = run_collection("kosaf-api", CollectOptions(data_dir=tmp_path, client=fake.client()),
                            progress=events.append)
    assert result.listed == 2
    assert len(result.warnings) == 1 and "상한" in result.warnings[0]
    assert any(e.kind == "warning" for e in events)


def test_user_max_pages_does_not_warn(odcloud, tmp_path):
    result = run_collection("kosaf-api", CollectOptions(
        data_dir=tmp_path, client=odcloud.client(), max_pages=1, dry_run=True))
    assert not result.warnings


def test_host_not_allowed_is_not_reported_as_non_json():
    client = PoliteClient(allowed_hosts={"example.invalid"}, default_interval=0.5,
                          sleep=lambda s: None)
    src = KosafApiSource(client, KEY)
    with pytest.raises(kosaf_api.KosafApiError) as e:
        src.resolve_endpoint()
    assert "허용하지 않은 호스트" in str(e.value) and "JSON" not in str(e.value)
