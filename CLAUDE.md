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
  - 워커·DB 저장소는 DDL을 실행하지 않는다 (ADR-004). 테스트용 DDL 사본 `tests/sql/collection_runs.sql`·`tests/sql/notices.sql`·`tests/sql/structuring_runs.sql`은 BE `prisma/migrations`가 바뀌면 같이 고친다 (`notices.sql`은 BE 마이그레이션이 push되기 전 docs `tech/erd/tables.md` 계약 기준으로 썼다 — 대조 필요). SQL은 파라미터 바인딩만.
  - 저장소: `--store db`(기본, `notices` upsert — `store_db.py`)·`--store file`. CLI·워커 테스트가 개발 DB에 쓰지 않게 테스트는 `DATABASE_URL`을 비우고 임시 DB만 쓴다. 파일 → DB 이전은 `collect import-files --from <폴더>` (사람이 개발 DB에).
  - `kosaf_api`(한국장학재단 API, 세종대 아님): 에이전트도 `--dry-run`으로 확인 가능(개발 DB에는 쓰지 않는다). 인증키 `DATA_GO_KR_SERVICE_KEY`는 로그·예외·출력·커밋에 절대 넣지 않는다 (헤더로만 보내고 `mask_secret`). 요청 간격 호스트당 0.5초 이상.
  - `dreamspon`(새 장학금 후보 찾기, `DREAMSPON_ENABLED` 기본 꺼짐): 제목·운영기관·신청기간·원문 링크만 **파일로** 저장한다. 요약 본문·이미지·첨부를 받거나 DB에 쓰게 바꾸지 않는다. 에이전트는 `--dry-run`만, 저장하는 실행은 사람이.
  - `.env`는 읽거나 출력하지 않는다 (공공데이터포털 키 등). 키 이름은 `.env.example`에.
- LLM 호출은 공고당 1회. 테스트·CI는 `LLM_MOCK=true`로 외부 API를 부르지 않는다.
  - **에이전트는 실제 Anthropic API를 부르지 않는다.** 구조화 CLI(`python -m sejong_pipeline.structure`)·`eval run`은 항상 `LLM_MOCK=true`로만 실행 (`--help`·`--dry-run`은 가능). 실제 실행은 사람이 한다. `ANTHROPIC_API_KEY`가 든 `.env`는 읽지도 출력하지도 않는다. 명령·예상 비용은 README "공고 구조화".
  - 비용은 "예상"과 **"최악"**(캐시 없음·출력=max_tokens 8000·100K 초과 고가 단가)을 같이 보여 주고 `--max-cost-usd`는 최악값과 비교한다. 입력 추정 100K 토큰 초과 공고는 제외. 미수거 배치와 겹치는 공고는 제출하지 않는다(`--resume`).
  - **mock 결과는 DB에 쓰지 않는 게 기본**이다. 필요하면 `--allow-mock-db` (`model='mock'`, status `structured`, 게시 안 함).
  - 후처리는 quote 안에 조건의 기준값(수치·금액·날짜)이 있는지도 검증하고, 어긋나면 `unparsed`로 보낸다. 모르면 unparsed — 잘못된 "지원 가능"이 가장 나쁜 실패다.
  - 모델 ID는 `claude-haiku-5-5` 그대로(날짜 접미사 금지). `temperature` 등 샘플링 파라미터는 보내지 않는다. 거절은 `stop_reason == "refusal"`. SDK 사용법은 추측하지 말고 `.venv/.../anthropic/` 타입에서 확인.
  - **LLM 출력용 스키마** `schema/eligibility.v1.llm.schema.json`은 원 스키마에서 `scripts/gen_llm_schema.py`로 생성한다 (손으로 고치지 않는다, CI가 최신 여부 검사). 원 스키마를 바꾸면 `bash scripts/gen_models.sh`와 함께 `uv run python scripts/gen_llm_schema.py`도 돌린다. 스키마는 **평평하게**(`anyOf` 없음) 만들고 모델 출력은 `structuring/flat.py`의 `flat_to_record`로 원 스키마 레코드로 바꾼 뒤 기존 검증을 거친다. 조건·규칙 타입이나 필드를 바꾸면 `flat.py`의 필드 표도 같이 고친다 (표가 원 스키마와 어긋나면 생성이 실패한다). 구조화 출력은 스키마가 커서 API가 거부함(2026-12-17 확인) — 기본은 JSON 모드(`LLM_STRUCTURED_OUTPUT` 기본 false: `output_config.format` 없이 프롬프트로만 JSON 요청, 펜스·잡문 제거 후 파싱, 실패는 `invalid_output`). true는 선택 사항. 한국장학재단 공고의 일정은 후처리가 `모집시작일`·`모집종료일` 칸으로 직접 만든다 (LLM `schedule`은 버림).
  - 프롬프트(`structuring/prompt.py`)의 시스템 지시문은 공고마다 같은 고정 문자열이다 (캐시 대상). 공고별 내용을 섞지 않는다. 학과 코드 목록은 `data/departments.json`에서 생성.
  - 구조화 DB 저장(`structuring/db.py`)은 공고당 1트랜잭션, 관리자 수정본(`structured_by = admin`)이 있는 공고는 건너뛴다. 실제 usage는 `data/llm-usage.jsonl`(커밋 안 함)에 쌓는다.
- `eval/goldset/`의 라벨(JSON)은 사람이 직접 단다. 에이전트가 라벨을 만들거나 고치지 않는다 (정확도 평가 기준). 라벨링 도구·채점 테스트의 라벨은 임시 폴더(`tmp_path`)에만 만든다.
  - 라벨링 도구(`python -m sejong_pipeline.label serve`)와 라벨 형식 `schema/goldset-label.v1.schema.json`(채점 5필드 부분 집합, 자격요건 스키마 `$ref`). **LLM 출력을 라벨에 미리 채우는 기능·외부 네트워크 호출을 넣지 않는다.** 서버는 `127.0.0.1` 전용, 원문 목록(whitelist) 밖 경로 거부, 원문 `.txt`는 쓰지 않고 라벨은 임시 파일 + `os.replace`. 프런트는 `label/static/` 정적 HTML+JS 한 쌍(빌드 도구·새 의존성 없음). 시범 라벨은 `eval/goldset-pilot/<이름>/`(gitignore).
  - 저장은 `PUT {"base_hash", "label"}`: 공고를 열 때 받은 `label_hash`와 지금 파일 해시가 다르면 409(덮어쓰기 방지, 화면에 "다른 곳에서 저장됨 — 다시 불러오기"). 전체 스키마 라벨·깨진 JSON은 읽기 전용(403). `--out`이 `--goldset`과 같으면(공용 폴더) 콘솔·화면에 경고.
  - 채점: 예측 `notice_type != application`은 5필드 오답, 날짜는 KST, `term != specific`이면 `year`·`semester`와 `grade_level.basis`(스키마 §5-1, 결정 사항)는 비교에서 뺀다. 읽지 못한 JSON은 오류(종료 코드 2), 최종 보고는 `eval score --strict`(미완료·깨진 라벨이 있으면 종료 코드 1).
  - FR 관리자 페이지(`/admin/labeling`)가 이 도구를 iframe으로 띄운다(프록시 `/labeling-tool`, Host는 `127.0.0.1:8765`로 바뀌어 온다). 그래서 **정적 페이지의 요청은 모두 상대 경로**(`api/...`, `app.js`)로 두고 절대 `/api`를 쓰지 않는다. `serve --mode pilot|final`(기본 final): pilot은 요청마다 `?labeler=이름`(한글·영문·숫자·`-_` 1~20자, 정규식 `fullmatch`)으로 `eval/goldset-pilot/<이름>/`를 정하고 그 이름의 라벨만 보이며 목록은 시범 10건(manifest 위에서부터 출처별 5건)뿐. `--out`·`--labeler`는 계속 우선. `--allowed-host`는 Host 허용만 늘리고 바인딩은 127.0.0.1 고정(`--bind` 만들지 않는다). 명령은 README "관리자 페이지에서 쓰기".
  - 서버 테스트는 실제 서버를 임의 포트로 띄워 urllib로 호출한다. 프런트 변경은 헤드리스 브라우저(playwright 등을 레포 밖에 설치)로 한 건 라벨링 → 저장 → 파일 확인까지 직접 보고 스크린샷으로 확인한다.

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
| LLM 스키마 재생성 | `uv run python scripts/gen_llm_schema.py` (`--check`: 최신 여부) |
| 구조화 (에이전트는 `LLM_MOCK=true`만) | `LLM_MOCK=true uv run python -m sejong_pipeline.structure --dry-run` |
| 정확도 채점 (API 없음) | `uv run python -m sejong_pipeline.eval score --labels eval/goldset --pred eval/runs/<시각> [--strict]` |
| 라벨링 도구 (사람이) | `uv run python -m sejong_pipeline.label serve --labeler 이름 [--out eval/goldset-pilot/이름]` (맥·Windows 동일) |
| 라벨 검증 (도구 형식) | `uv run python -m sejong_pipeline.schema.validate --kind goldset-label --check-quotes [--require-complete] [--source-dir eval/goldset] <폴더>` |
| 시범 라벨 두 벌 비교 | `uv run python -m sejong_pipeline.eval agree --a eval/goldset-pilot/이름A --b eval/goldset-pilot/이름B` |
