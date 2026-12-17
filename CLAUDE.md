# sejong-scholarship-pipeline

@../sejong-scholarship-docs/guides/agent-rules.md

## 이 레포 규칙

- 스택: Python 3.13 · uv · pytest · ruff. 의존성은 `uv add`로만.
- **자격요건 스키마의 원본**: `schema/eligibility.v1.schema.json`. 바꾸면 같은 PR에서 `bash scripts/gen_models.sh`로 `src/sejong_pipeline/schema/models.py` 재생성 (직접 수정 금지, CI가 최신 여부 검사), 예시·판정 케이스·docs `tech/eligibility-schema-v1.md`도 같이 고친다.
- 검증은 `parse_record()`(JSON Schema 검증 후 모델 변환)를 쓴다. 생성된 Pydantic 모델만으로는 if/then 규칙이 빠져 느슨하다.
- `fixtures/judgment/*.json`은 BE 매칭 엔진·FR 클라이언트 판정이 같이 쓰는 테스트 입력이다. 기대값을 바꾸면 spec 근거를 PR에 적는다.
- `data/departments.json`의 학과 코드는 라벨·LLM 출력이 공유한다. 코드를 바꾸거나 지우지 않는다 (추가·별칭만).
- 수집기: 출처별 요청 간격 강제(세종대 10초), 첨부파일 스위치 기본 꺼짐(ADR-009), 원본 HTML·CSV 캐시는 커밋하지 않는다.
  - 수집 CLI(`python -m sejong_pipeline.collect`)는 **사람이 실행한다.** 에이전트는 실행하지 않는다 (`--help`만 가능). 명령·예상 소요는 README "공고 수집".
  - 수집기 테스트는 `tests/fixtures/sejong_board/`의 최소 HTML과 `httpx.MockTransport`만 쓴다. 실제 네트워크 요청은 conftest가 막는다.
  - 첨부 스위치(`SEJONG_ATTACHMENTS_ENABLED`, `--attachments`)는 학교 허가 전 운영 금지, 로컬 개발은 지도교수 승인 범위. 첨부 요청은 세종대 호스트만.
  - 수집 워커(`python -m sejong_pipeline.worker`, ADR-010)도 세종대에 요청하므로 **사람이 켠다.** 에이전트는 실제 세종대 대상(`sejong_board` 요청이 있는 DB)으로 실행하지 않는다 (`--help`만 가능). 워커 테스트는 가짜 출처(`tests/worker/conftest.py`)와 임시 DB(`sejong_scholarship_worker_test_<랜덤>`, 끝나면 그 DB만 지움)로만.
  - 워커·DB 저장소는 DDL을 실행하지 않는다 (ADR-004). 테스트용 DDL 사본 `tests/sql/collection_runs.sql`·`tests/sql/notices.sql`은 BE `prisma/migrations`가 바뀌면 같이 고친다 (`notices.sql`은 BE 마이그레이션이 push되기 전 docs `tech/erd/tables.md` 계약 기준으로 썼다 — 대조 필요). SQL은 파라미터 바인딩만.
  - 저장소: `--store db`(기본, `notices` upsert — `store_db.py`)·`--store file`. CLI·워커 테스트가 개발 DB에 쓰지 않게 테스트는 `DATABASE_URL`을 비우고 임시 DB만 쓴다. 파일 → DB 이전은 `collect import-files --from <폴더>` (사람이 개발 DB에).
  - `kosaf_api`(한국장학재단 API, 세종대 아님): 에이전트도 `--dry-run`으로 확인 가능(개발 DB에는 쓰지 않는다). 인증키 `DATA_GO_KR_SERVICE_KEY`는 로그·예외·출력·커밋에 절대 넣지 않는다 (헤더로만 보내고 `mask_secret`). 요청 간격 호스트당 0.5초 이상.
  - `.env`는 읽거나 출력하지 않는다 (공공데이터포털 키 등). 키 이름은 `.env.example`에.
- LLM 호출은 공고당 1회. 테스트·CI는 `LLM_MOCK=true`로 외부 API를 부르지 않는다.
- `eval/goldset/`의 라벨(JSON)은 사람이 직접 단다. 에이전트가 라벨을 만들거나 고치지 않는다 (정확도 평가 기준).

## 명령

| 할 일 | 명령 |
|---|---|
| 설치 | `uv sync` |
| 테스트 · 린트 | `uv run pytest` · `uv run ruff check .` |
| 모델 재생성 | `bash scripts/gen_models.sh` |
| 수집 (사람만) | `uv run python -m sejong_pipeline.collect sejong-board --max-pages 1 --only-new` |
| 한국장학재단 API | `uv run python -m sejong_pipeline.collect kosaf-api --dry-run` (저장은 `--dry-run` 없이) |
| 파일 저장분 → DB (사람만) | `uv run python -m sejong_pipeline.collect import-files --from data/raw/sejong_board` |
| 수집 워커 (사람만) | `uv run python -m sejong_pipeline.worker` (`--once`: 1건만) |
| 검증 | `uv run python -m sejong_pipeline.schema.validate --kind eligibility <파일·폴더>` |
