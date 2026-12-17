# sejong-scholarship-pipeline

장학 공고 수집 · 첨부파일 파싱 · LLM 자격요건 구조화 (Python)

설계 문서는 [sejong-scholarship-docs](https://github.com/sejong-scholarship/sejong-scholarship-docs)를 참고한다.

## 시작하기

```bash
uv sync
uv run pytest
```

## 공고 수집 (세종대 장학 게시판)

**사람이 직접 실행한다.** AI 에이전트는 `www.sejong.ac.kr`에 요청하지 않는다 (robots.txt가 `ClaudeBot`·`GPTBot` 차단).
수집기는 자체 User-Agent로 robots.txt를 먼저 확인하고, 요청 사이 10초 이상 쉰다 (`Crawl-delay: 10`, 프로세스를 다시 띄워도 `data/raw/requests.log`로 유지).

```bash
cp .env.example .env   # 처음 한 번 (SEJONG_ATTACHMENTS_ENABLED=false 유지)

# 목록만 확인 (상세·저장 안 함, 요청 2건 ≈ 10초)
uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --dry-run

# 전체 백필 (2019년 이후 약 315건 + 목록 32페이지 ≈ 요청 350건 × 10초 ≈ 1시간)
uv run python -m sejong_pipeline.collect sejong-board --since 2019-01-01

# 이후 증분 (첫 페이지에서 새 글만 ≈ 요청 2~4건, 1분 이내)
uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --only-new

# 최근 글 수정 여부까지 다시 확인 (3페이지 ≈ 요청 34건, 약 6분)
uv run python -m sejong_pipeline.collect sejong-board --max-pages 3
```

- 저장소: `--store db`(기본, `DATABASE_URL`의 `notices` 테이블 upsert) 또는 `--store file`(`data/raw`). `DATABASE_URL`이 없으면 안내를 출력하고 파일 저장으로 진행한다 (`--store db`를 명시했는데 없으면 오류). `--dry-run`은 DB에 접속하지 않는다.
- 시작할 때 대상·요청 간격·첨부 스위치를, 끝날 때 `new · changed · unchanged · skipped · failed` 집계를 출력한다.
- 결과: `--store file`이면 `data/raw/sejong_board/<articleNo>.json`(원문 + `content_hash`)·실행 기록 `data/raw/runs/` (커밋 안 함). `--store db`이면 `notices` 행 (실행 기록은 워커가 `collection_runs`에 쓴다 — CLI 직접 실행은 남기지 않는다).
- DB upsert 규칙 (docs `tech/erd/tables.md`): `(source, source_id)` 기준, 해시가 같으면 `fetched_at`만. 다르면 본문·첨부·해시 갱신 + (`current_record_id`가 관리자 수정본이면 `needs_review = true`, 아니면 `status = collected`로 재구조화 대기). 신청 공고가 아니면(`notice_type != application`) `status = hidden`, `status_reason = 'not_application'`.
- Ctrl+C 한 번이면 진행 중 요청 뒤 멈추고 지금까지 결과를 저장한다 (두 번이면 즉시 중단).
- 코드에서 부를 때는 `sejong_pipeline.collect.run_collection(source, CollectOptions(...), progress)` (수집 워커가 같은 함수를 부른다, ADR-010). 출처는 `collect.SOURCES` 레지스트리.

### 기존 파일 저장분을 DB로 옮기기 (사람이, 개발 DB에)

```bash
export DATABASE_URL=postgresql://<사용자>@localhost:5432/sejong_scholarship_dev   # 또는 .env에
uv run python -m sejong_pipeline.collect import-files --from data/raw/sejong_board
```

폴더 안 `*.json`(`runs/` 제외)을 `notices`로 upsert하고 `new · changed · unchanged · failed`를 센다. 같은 폴더를 다시 가져와도 결과는 같다 (해시가 같으면 `unchanged`). 첫 수집 시각(`first_seen_at`)은 파일의 `first_collected_at`을 쓴다. 접속 대상은 비밀번호 없이 출력한다.

## 한국장학재단 학자금지원정보 API (`kosaf_api`)

세종대 요청이 아니므로 AI 에이전트도 `--dry-run`으로 확인할 수 있다. 공공데이터포털 15028252, 인증키는 `.env`의 `DATA_GO_KR_SERVICE_KEY` (일반 인증키, `.env.example` 참고).

```bash
uv run python -m sejong_pipeline.collect kosaf-api --dry-run   # 목록만: 최신 버전·전체 행·4년제 대상 행 수 (저장 안 함, 요청 약 7건)
uv run python -m sejong_pipeline.collect kosaf-api             # DB notices에 upsert (--store file도 가능)
```

- 월별 버전 경로(`/15028252/v1/uddi:…`)는 Swagger 문서(`infuser.odcloud.kr/oas/docs?namespace=15028252/v1`)의 경로별 `summary` 끝 날짜가 가장 늦은 것을 고른다. 선택한 버전은 실행할 때 출력한다.
- `page`/`perPage=500`으로 전 행을 읽는다. 호스트(`api.odcloud.kr`, `infuser.odcloud.kr`)당 요청 간격 0.5초 이상. 인증키는 `Authorization: Infuser <키>` 헤더로만 보내 URL·요청 로그에 남지 않고, 오류 메시지에도 가린다.
- 행 → 공고: `source_id = sha1(운영기관명|상품명)[:16]`, 제목 = 상품명, 기관 = 운영기관명, 본문 = `컬럼명: 값` 줄(빈 값과 버전마다 바뀌는 `번호` 제외), `url` = 홈페이지 주소, `posted_at` = 모집시작일. 상품구분이 장학금이 아닌 행(`학자금` 대출·이자지원)은 `notice_type = other`.
- 대학구분에 `4년제`가 없는 행은 저장하되 `status = hidden`, `status_reason = 'not_target'`.
- 수집 워커에서는 DB 출처 키 `kosaf_api`로 동작한다 (`collection_schedules` 시드는 BE 마이그레이션).

**첨부파일 스위치 주의 (ADR-009)**: `--attachments` 또는 `SEJONG_ATTACHMENTS_ENABLED=true`는 robots.txt가 금지한 첨부 경로를 요청한다.
학교(학생지원과·전산정보처) 서면 허가 전에는 운영 환경에서 켜지 않는다. 로컬 개발에서는 지도교수 승인 범위에서만 켠다.
켜도 신청 공고의 PDF만 받으며(크기 상한 20MB, `%PDF-` 확인), HWP/HWPX는 `unsupported`로 남긴다.

## 수집 워커 (관리자 화면 버튼 · 자동 실행)

관리자 화면의 "수집 실행" 버튼(BE `POST /admin/collection-runs`)과 자동 실행 시각(`collection_schedules`)은 DB `collection_runs`에 **요청만 넣는다.**
실제 수집은 이 워커가 요청을 가져가 `run_collection()`으로 실행하고, 진행(`progress`·`heartbeat_at`)과 결과(`result`·`error`)를 같은 행에 적는다 — 관리자 화면은 그 행을 보여준다 (ADR-010).
**워커가 꺼져 있으면 버튼을 눌러도 `queued`로 남는다** (관리자 화면에 "수집기가 응답하지 않음").

**세종대 요청은 워커를 켠 사람의 PC에서 나간다.** 수집 CLI와 같이 요청 간격 10초 이상·robots.txt 준수. AI 에이전트는 워커를 실제 세종대 대상으로 실행하지 않는다.

```bash
# 준비: BE 마이그레이션이 적용된 개발 DB (BE와 같은 DATABASE_URL)
export DATABASE_URL=postgresql://<사용자>@localhost:5432/sejong_scholarship_dev   # 또는 .env에

uv run python -m sejong_pipeline.worker            # 켜 두기 (5초마다 대기열 확인, Ctrl+C로 종료)
uv run python -m sejong_pipeline.worker --once     # 대기열 1건만 처리하고 종료 (수동 확인용)
uv run python -m sejong_pipeline.worker --poll 10 --data-dir data/raw
```

- 수집 결과는 기본으로 같은 DB의 `notices`에 쓴다 (`--store file`이면 `--data-dir`). `notices`·`scholarship_records`가 없으면 시작하지 않는다.
- 시작할 때 DB(비밀번호 제외)·워커 ID(`호스트명-PID`)·첨부 스위치 상태를 출력한다.
- 요청 옵션 `{maxPages, since, onlyNew, attachments}` → 수집 옵션. **첨부는 요청의 `attachments=true`와 이 PC의 `SEJONG_ATTACHMENTS_ENABLED=true`가 둘 다일 때만** 받는다 (ADR-009). 실제 적용 값은 `result.attachments_enabled`.
- 30초마다 자동 실행 시각(Asia/Seoul)을 확인해 지난 슬롯이면 `trigger=schedule` 요청을 넣는다. 워커가 꺼져 있던 동안 지난 슬롯은 가장 최근 1개만 넣고, 같은 출처가 이미 대기·실행 중이면 그 슬롯은 건너뛴다.
- 진행은 최소 2초 간격으로 묶어 쓰고 heartbeat는 15초마다. 관리자 취소(`cancel_requested`)는 1초 안에 확인해 진행 중 요청 뒤 멈추고 `cancelled`로 기록한다.
- `running`인데 heartbeat가 5분 넘게 없는 실행(워커가 죽은 경우)은 다음에 켜진 워커가 `failed`(`worker lost`)로 정리한다.
- Ctrl+C 한 번: 실행 중이면 진행 중 요청 뒤 멈추고 `cancelled`("워커 종료로 취소")로 기록한 뒤 종료. 두 번: 즉시 중단.
- 상태 규칙: 목록 요청 자체가 실패하면 `failed`, 개별 공고 실패만 있으면 `succeeded`(집계 `failed`에 수). 예외는 `failed` + `error` 한 줄.

워커·DB 저장소 테스트는 로컬 PostgreSQL에 임시 DB(`sejong_scholarship_worker_test_<랜덤>`)를 만들어 `tests/sql/collection_runs.sql`·`tests/sql/notices.sql`(BE 마이그레이션 사본)을 적용하고 끝나면 그 DB만 지운다.
접속은 `WORKER_TEST_ADMIN_URL`(기본 `dbname=postgres`, 로컬 소켓). PostgreSQL이 없으면 로컬에서는 건너뛰고, CI에서는 실패한다.

자격요건 스키마 원본은 `schema/eligibility.v1.schema.json`, 설계는 docs `tech/eligibility-schema-v1.md`.

## 브랜치

- `main`: 배포 기준
- `develop`: 기본 · 통합 브랜치
- 기능 작업은 `develop`에서 `feat/*` `fix/*` 브랜치를 만들어 PR로 머지한다 (GitHub Flow).
