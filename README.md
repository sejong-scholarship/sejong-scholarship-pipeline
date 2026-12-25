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

## 드림스폰 — 새 장학금 후보 (`dreamspon`, 기본 꺼짐)

모집 중인 글의 **제목·운영기관·신청기간·원문 공고 링크만** `data/raw/dreamspon/`에 저장한다. 요약 본문·이미지·첨부는 저장하지 않고,
DB에도 쓰지 않는다. 관리자가 원문 공고를 보고 수동 등록한다. 요청 간격 10초, 목록 최대 5페이지. robots.txt는 장학 목록·상세를 허용한다(2026-12-25 확인).
이용약관은 공개 페이지에서 찾지 못했다 — 업체가 중단을 요청하거나 차단하면 스위치를 끈다.

```bash
DREAMSPON_ENABLED=true uv run python -m sejong_pipeline.collect dreamspon --dry-run    # 목록만
DREAMSPON_ENABLED=true uv run python -m sejong_pipeline.collect dreamspon --only-new   # 새 후보 저장
```

끄기: `.env`의 `DREAMSPON_ENABLED=false`(또는 줄 삭제). 꺼져 있으면 요청을 한 건도 보내지 않는다.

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

### 관리자 화면에서 LLM 구조화 (워커의 구조화 대기열, ADR-012)

같은 워커가 `structuring_runs` 요청도 처리한다. 수집 루프와 **별도 스레드·별도 DB 연결**이라 긴 배치가 수집을 막지 않는다. `--queues collection,structuring`(기본 둘 다)로 고른다.

1. 관리자가 요청 → `estimating`: 워커가 대상·비용을 계산해(`structure --dry-run`과 같은 함수, API 호출 없음) `estimate`를 쓰고 `awaiting_approval`로 바꾼다. 대상이 0건이면 바로 `succeeded`.
2. 관리자가 예상·최악 비용을 보고 승인 → `queued`: 워커가 가져가 **다시 계산**한다. 최악 비용이 승인값의 1.1배나 상한을 넘으면 `failed`. 아니면 일반 호출 또는 배치로 실행하고 공고마다 로그 한 줄, 진행·heartbeat(10초마다)를 쓴다.
3. 일반 호출은 공고 사이마다 취소를 확인한다. 배치는 제출 뒤 취소하지 않는다. heartbeat가 5분 넘게 없으면 다음 워커가 `failed`("worker lost")로 정리한다.

로그는 `run_logs`(수집·구조화 공용, 줄당 500자·실행당 5,000줄, 비밀값은 가림). 환경변수: `ANTHROPIC_API_KEY`(출력하지 않음, 없고 `LLM_MOCK`도 아니면 승인 불가), `LLM_MOCK`, `STRUCTURING_MAX_COST_USD`(기본 2.0). usage·배치 상태는 `--structuring-data-dir`(기본 `data`, 구조화 CLI와 같은 폴더)에 쌓는다. `LLM_MOCK`이면 결과를 DB에 쓰지 않고 집계(`result.counts.structured`, `mock=true`)와 로그(`[mock] …`)만 남긴다. 실제 API 비용이 드니 켜고 승인하는 것은 사람이 한다.

워커·DB 저장소 테스트는 로컬 PostgreSQL에 임시 DB(`sejong_scholarship_worker_test_<랜덤>`)를 만들어 `tests/sql/collection_runs.sql`·`notices.sql`·`structuring_runs.sql`(BE 마이그레이션 사본)을 적용하고 끝나면 그 DB만 지운다.
접속은 `WORKER_TEST_ADMIN_URL`(기본 `dbname=postgres`, 로컬 소켓). PostgreSQL이 없으면 로컬에서는 건너뛰고, CI에서는 실패한다.

자격요건 스키마 원본은 `schema/eligibility.v1.schema.json`, 설계는 docs `tech/eligibility-schema-v1.md`.

## 공고 구조화 (Claude Haiku 5.5)

`notices.status = collected`인 신청 공고를 공고당 LLM 1회로 구조화해 `scholarship_records`에 새 버전(`structured_by = llm`)으로 저장하고 `notices.current_record_id`를 갱신, `status = published`(자동 게시)로 바꾼다.
계약: docs `tech/structuring.md` · ADR-005 · 스키마 `tech/eligibility-schema-v1.md`. 모델 `claude-haiku-5-5`, `output_config = {effort: low, format: json_schema}`, 시스템 지시문은 `cache_control`(프롬프트 캐싱).

**실제 API 호출은 사람만 한다.** 테스트·CI·AI 에이전트는 `LLM_MOCK=true`(규칙 기반 가짜 응답, 비용 0, 키 불필요)로만 돌린다. mock 결과를 DB에 쓰려면 `--allow-mock-db`가 필요하고, 그때도 `model = 'mock'`·`status = structured`(게시 안 함)로만 저장한다 (실제 모델 이름·`published`로 개발 DB에 섞이지 않게). `.env`에는 `ANTHROPIC_API_KEY=`(실제 키)와 `LLM_MOCK=false`를 둔다 (`.env.example`).

```bash
# 사람이 실행하는 순서 (DATABASE_URL은 BE 마이그레이션이 적용된 개발 DB)
uv run python -m sejong_pipeline.structure --dry-run                  # 1. 대상·예상 토큰·예상 비용만 (API 호출 없음)
uv run python -m sejong_pipeline.structure --limit 10 --yes           # 2. 소량 (일반 호출)
uv run python -m sejong_pipeline.eval run --goldset eval/goldset --out eval/runs/<시각> --yes   # 3. 정답셋 구조화 (라벨은 사람이 달아 둔 뒤)
uv run python -m sejong_pipeline.eval score --labels eval/goldset --pred eval/runs/<시각> --json eval/runs/<시각>/_score.json   #    채점 (API 없음, --strict: 미완료·깨진 라벨이면 실패, --json: 그래프·표용 결과 파일)
uv run python -m sejong_pipeline.structure --batch --limit 2000 --yes # 4. 전체 (Message Batches, 50% 할인)
uv run python -m sejong_pipeline.structure --resume <batch_id>        #    Ctrl+C로 끊었으면 결과만 수거
```

- 옵션: `--source kosaf_api|sejong_board|manual` · `--limit`(기본 10) · `--batch` · `--resume <batch_id>` · `--max-cost-usd`(기본 2, **최악 비용** 기준) · `--yes` · `--dry-run` · `--retry-failed`(failed 공고 재처리) · `--allow-mock-db`(LLM_MOCK 결과의 DB 쓰기 허용)
- **안전장치**: 시작할 때 대상 건수·예상 입력/출력 토큰·**예상 비용과 최악 비용**을 출력한다. `--yes`가 없으면 거기서 끝 (종료 코드 1), **최악 비용**이 `--max-cost-usd`를 넘으면 `--yes`가 있어도 거부 (종료 코드 3). 입력 추정이 100K 토큰을 넘는 공고는 고가 단가 구간이라 대상에서 빼고 목록을 출력한다. 아직 수거하지 않은 배치(`data/llm-batches/*.json`의 `collected: false`)에 같은 공고가 있으면 중복 제출을 거부하고 `--resume <id>`를 안내한다 (종료 코드 4). mock 결과를 `--allow-mock-db` 없이 DB에 쓰려 하면 거부 (종료 코드 5). `--dry-run`·`--yes` 확인 전에는 API 키도 읽지 않는다. API 오류가 3번 연속 나면 중단한다. 실행 후 실제 usage를 `data/llm-usage.jsonl`에 쌓고 이번 합계와 누적(실제 호출분)을 출력한다.
- **비용 추정식** (로컬 계산, `structuring/cost.py`): 토큰 ≈ 한글·한자 1글자당 1, 공백 0.25, 그 밖 0.3. 단가: 입력 $0.10/MTok, 출력 $0.50/MTok (프롬프트 100K 토큰 초과는 고가 구간 입력 $0.50 · 출력 $2.50), 캐시 읽기 ×0.1, 캐시 쓰기 ×1.25, Batch는 합계 ×0.5.
  - **예상**: 입력 = (시스템 지시문+스키마 `P` 토큰) 첫 건 캐시 쓰기, 이후 캐시 읽기 + 공고별 입력 `U_i`(원문+30). 출력 = 건당 3,000 토큰 가정.
  - **최악**: 캐시 없음(건마다 `P+U_i` 전액) + 출력 = `max_tokens` 8,000 (단가 구간 적용). `--max-cost-usd`는 이 값과 비교한다. `max_tokens` 8,000의 근거: 2026-12-17 실측 출력(생각 토큰 포함)이 건당 평균 약 3,430토큰이고 4,000에서 9건 중 2건이 잘렸다. 넘으면 `truncated`로 실패 처리(재처리 대기)한다.
  - 정답셋 표본 평균 길이(공고 입력 약 850 토큰, 고정 부분 약 7,800 토큰)로 외삽한 **1,224건 Batch: 예상 약 $1.02 · 최악 약 $1.75**, **1,500건 Batch: 예상 약 $1.25 · 최악 약 $2.15** (기본 상한 $2는 1,500건 최악에서 넘으므로 `--max-cost-usd 3` 등으로 올려야 한다. 실제와 다를 수 있다).
- Batches: 제출하면 `data/llm-batches/<batch_id>.json`에 공고 id·공고별 `content_hash`(제출 시점 원문)·`collected`를 적어 두고 30초마다 상태를 확인한다 (`--poll-seconds`). Ctrl+C면 batch id를 알려 주고 종료(코드 130), `--resume <batch_id>`로 결과를 `custom_id`(= notice id)로 맞춰 저장한다. 이미 처리된 공고는 건너뛰고, 제출 이후 원문(`content_hash`)이 바뀐 공고의 결과는 버린다 (`skipped_changed`, 공고는 `collected` 그대로 → 다시 구조화). 수거를 마치면 `collected: true`.
- 후처리 (`structuring/postprocess.py`): 근거 `quote`가 원문(공백 정규화)에 없거나 공백 제외 6자 미만이거나 조건의 기준값(수치·금액·비율·일정 날짜; "100만원"·"80%"·"3학년" 같은 표기 차이는 허용)이 quote 안에 없는 조건·규칙(원래 quote는 `unparsed` text에 남긴다), 학과 코드 목록에 없는 조건, 조건 단위 스키마 위반은 그 항목만 `unparsed`(근거 null)로 옮긴다. 레코드 전체가 무효면 `failed`/`invalid_output`, `stop_reason = refusal`이면 `refusal`, `max_tokens`면 `truncated` (재처리 대기). `source`·`schema_version`은 공고 정보로 덮어쓴다. 신청 공고인데 조건·`unparsed`가 모두 비면 `unparsed`에 "자격요건이 추출되지 않음 — 원문 확인 필요"를 넣고 게시한다 (학생에게 확인 필요로 보인다). 공고 원문은 `<notice>`…`</notice>`로 감싸 데이터로만 다룬다 (프롬프트 인젝션 방어). 관리자 수정본이 있는 공고는 건너뛰고, 원문이 구조화 중 바뀌었으면 저장하지 않는다.
- LLM 출력용 스키마 `schema/eligibility.v1.llm.schema.json`: 원 스키마에서 **평평하게** 생성한다 (`anyOf` 0개). 조건 12종은 `FlatCondition` 객체 하나(`type` + 공유 값 필드 `tags`·`names`·`basis`·`min`·`max` …, OR 묶음은 `type: any_of` + `groups`), 중복 규칙 7종은 `FlatDuplicateRule` 하나, 근거는 `quote`·`source_field`. API가 `400 compiled grammar is too large`로 거부했던 문제를 피하려는 것이다. 받은 출력은 `structuring/flat.py`의 `flat_to_record`가 원 스키마 레코드로 바꾸고(타입에 없는 필드가 채워진 조건·규칙은 `unparsed`), 그 뒤 기존 후처리(quote 검증·`parse_record`)를 그대로 거친다. `uv run python scripts/gen_llm_schema.py`로 생성 (크기 지표 출력, CI가 최신 여부 검사).
- `LLM_STRUCTURED_OUTPUT`(기본 false): 기본은 JSON 모드 — `output_config.format` 없이 시스템 프롬프트에 스키마를 넣어 JSON만 요청하고, 출력의 코드 펜스·앞뒤 잡문은 벗겨 파싱한다. 구조화 출력(`true`)은 스키마가 커서 API가 `400 compiled grammar is too large`로 거부함(2026-12-17 확인) — 선택 사항. 어느 쪽이든 같은 변환·검증을 거치고, JSON 파싱 실패는 `invalid_output`. 한국장학재단 공고의 `schedule`은 LLM 대신 `모집시작일`·`모집종료일` 칸에서 직접 만든다.
- 정확도 평가 (`python -m sejong_pipeline.eval score`): 라벨(`eval/goldset/**/<source_id>.json`)과 예측을 `(source.type, source.source_id)`로 짝지어 핵심 필드 5개(스키마 §9, 필드마다 해당 타입 조건만 비교 — AnyOf 안에서도) 정확도·평균, 근거 검증 실패율, unparsed 비율, 필드별 틀린 사례를 출력한다. 예측 `notice_type`이 application이 아니면 그 공고는 5필드 모두 오답, 날짜는 KST 기준, `term`이 `specific`이 아니면 `year`·`semester`와 `grade_level.basis`는 비교하지 않는다. 읽지 못한 라벨·예측 JSON은 오류로 보고하고 종료 코드 2, `score --strict`는 미완료 라벨이나 읽지 못한 JSON이 하나라도 있으면 종료 코드 1(최종 보고용). `eval run`은 정답셋 `.txt`를 구조화해 `<out>/<source_id>.json` + `_run.json`(실행 통계)을 저장한다 (안전장치는 위와 같다).
- 로컬 확인 (에이전트도 가능): `LLM_MOCK=true uv run python -m sejong_pipeline.eval run --out /tmp/x --yes` → `eval score`.

## 정답셋 라벨링 도구 (로컬 웹)

채점 핵심 필드 5개(학년·학과·성적·소득·신청기간)만 사람이 원문을 보며 라벨링하는 도구. 파이썬 표준 라이브러리 서버(`127.0.0.1`에만 바인딩)이고 **LLM·외부 네트워크를 쓰지 않으며 LLM 출력을 미리 채우지 않는다.** 라벨 형식은 `schema/goldset-label.v1.schema.json`(자격요건 스키마 `$ref` 재사용, 부분 집합), 기준은 docs `process/labeling-guide.md`.

```bash
# 맥 · Linux (저장소 루트)
uv sync
uv run python -m sejong_pipeline.label serve --labeler 이름            # 라벨을 eval/goldset/<출처>/<id>.json에 저장
# Windows (PowerShell) — 같은 명령이다
uv sync
uv run python -m sejong_pipeline.label serve --labeler 이름
# 옵션: --goldset eval/goldset  --out <저장 폴더>  --port 8765  --no-browser (브라우저 자동 열기 끄기)
```

- 화면: 왼쪽 공고 목록(상태 배지·검색), 가운데 원문(근거로 쓴 구절 노란 표시), 오른쪽 5개 필드 폼. 원문에서 구절을 **드래그 → 조건 카드를 클릭해 선택 → "근거로 넣기"(Ctrl+Enter)**. 저장은 명시적(Ctrl+S), 자동 저장 없음. 서버가 스키마·학과 코드·근거(quote가 원문에 있는지)를 검사해 오류를 항목 옆에 보여 준다.
- 필드마다 조건을 달거나 "원문에 없음"을 체크해야 **완료**. 신청 공고가 아니면 유형만 바꿔 저장(**제외**, 표본 교체 대상).
- 원문 `.txt`는 쓰지 않는다. 라벨은 임시 파일에 쓴 뒤 `os.replace`로 바꾼다 (실패해도 기존 파일 유지).
- 덮어쓰기 방지: 공고를 열 때 받은 파일 해시(`label_hash`, 파일이 없으면 null)를 저장 때 `base_hash`로 보낸다(`PUT {"base_hash", "label"}`, 필수). 그 사이 파일이 바뀌었으면 서버가 **409**, 화면에 "다른 곳에서 저장됨 — 다시 불러오기"가 뜨고 저장되지 않는다(다시 불러오면 화면의 변경이 사라진다).
- 학년 카드에서 예외(`overrides`)도 입력한다: `grade_level`은 5년제·최종학년 학년 목록(예: "3학년 1학기 진학예정(5년제는 4학년)" → 학년 3 · 다음 학기 · 5년제 4), `completed_semesters`는 5년제·최종학년 최소·최대.
- 전체 스키마 라벨(`label_version` 없음)이나 깨진 JSON 파일은 읽기 전용으로 열리고 경고가 뜬다 (저장하면 다른 필드가 사라진다, 서버는 403).
- `--out`·`--mode pilot` 없이 띄우면(본 라벨링) 공용 `eval/goldset`에 저장하므로 화면 위에 "본 라벨링 — 공용 폴더" 배지와 경고가 뜬다.
- 라벨 검증: `uv run python -m sejong_pipeline.schema.validate --kind goldset-label --check-quotes eval/goldset` (`--source-dir eval/goldset`: 시범 폴더처럼 옆에 `.txt`가 없을 때, `--require-complete`: 미확정 필드도 실패).

### 관리자 페이지에서 쓰기 (FR `/admin/labeling`)

FR 관리자 페이지가 이 도구를 iframe으로 띄운다 (FR dev·preview 서버가 `/labeling-tool` → `127.0.0.1:8765`로 프록시, `changeOrigin`으로 Host를 `127.0.0.1:8765`로 바꿔 보낸다). 도구는 **사람이 따로 켜 둔다** (127.0.0.1 바인딩 그대로, 새 DB·BE API 없음).

```bash
# 시범 10건 (각자 자기 이름으로, 화면에서 이름 입력) — 맥·Windows 같음
uv run python -m sejong_pipeline.label serve --mode pilot --no-browser
# 본 라벨링 (공용 eval/goldset에 저장)
uv run python -m sejong_pipeline.label serve --no-browser
```

- 정적 페이지의 모든 요청이 상대 경로라 `http://localhost:5173/labeling-tool/` 아래에서도, 직접 `http://127.0.0.1:8765/`에서도 동작한다.
- `--mode pilot`: 화면 상단에서 라벨러 이름(한글·영문·숫자·`-_` 1~20자)을 입력하면 `eval/goldset-pilot/<이름>/`에 저장하고, **그 이름의 라벨만** 목록·API에 보인다 (서버는 요청마다 `?labeler=이름`을 받아 폴더를 정한다). 목록은 시범 10건(manifest 위에서부터 출처별 5건)뿐이다 (`--pilot-ids 출처/id,...`로 직접 지정 가능). 상단 배지 "시범 모드 — 다른 사람 라벨은 보이지 않습니다". 같은 PC에서 이름만 바꾸면 남의 폴더가 열리므로 **서로 보지 않고 다는 것은 사람 약속**이다.
- `--mode final`(기본): 저장 위치는 `eval/goldset`, 라벨러 이름은 화면 상단 입력 (브라우저 localStorage에 기억). 배지 "본 라벨링 — 공용 폴더".
- `--out`·`--labeler`를 주면 모드와 상관없이 그대로 우선한다 (옛 방식 호환).
- 배포 대비 `--allowed-host 도메인`(반복 가능)으로 허용 Host를 늘릴 수 있다. 기본은 `127.0.0.1`·`localhost`뿐이고, 바인딩 주소를 바꾸는 옵션은 없다.

### 시범 10건 (labeling-guide §5)

```bash
# 화면에서 이름을 고르는 방식(위): serve --mode pilot --no-browser
# 또는 각자 자기 폴더에 (옛 방식) (커밋하지 않음, .gitignore). 시범 10건 = manifest.csv 위에서부터 출처별 5건
uv run python -m sejong_pipeline.label serve --labeler 이규형 --out eval/goldset-pilot/이규형
uv run python -m sejong_pipeline.label serve --labeler 박서현 --out eval/goldset-pilot/박서현 --port 8766
# 검증 후 두 사람 라벨 비교 → 불일치 목록으로 함께 원문 보고 결정
uv run python -m sejong_pipeline.schema.validate --kind goldset-label --check-quotes --source-dir eval/goldset eval/goldset-pilot/이규형
uv run python -m sejong_pipeline.eval agree --a eval/goldset-pilot/이규형 --b eval/goldset-pilot/박서현
```

최종 라벨 1벌만 `eval/goldset/`에 커밋한다. `eval score`는 전체 스키마 라벨과 이 도구의 라벨을 모두 읽고, 미완료·application 아닌 라벨은 채점에서 빼고 개수를 보고한다 (`--strict`면 미완료가 있을 때 실패). `eval agree`는 두 사람의 `notice_type`이 다르면 5필드 모두 불일치로 세고, 한쪽만 완료인 공고는 별도 목록과 머리 요약 개수로 보여 준다.

## 브랜치

- `main`: 배포 기준
- `develop`: 기본 · 통합 브랜치
- 기능 작업은 `develop`에서 `feat/*` `fix/*` 브랜치를 만들어 PR로 머지한다 (GitHub Flow).
