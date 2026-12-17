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

- 시작할 때 대상·요청 간격·첨부 스위치를, 끝날 때 `new · changed · unchanged · skipped · failed` 집계를 출력한다.
- 결과는 `data/raw/sejong_board/<articleNo>.json`(원문 + `content_hash`), 실행 기록은 `data/raw/runs/` (커밋 안 함).
- Ctrl+C 한 번이면 진행 중 요청 뒤 멈추고 지금까지 결과를 저장한다 (두 번이면 즉시 중단).
- 코드에서 부를 때는 `sejong_pipeline.collect.run_collection(source, CollectOptions(...), progress)` (나중에 수집 작업 대기열 워커가 같은 함수를 부른다, ADR-010).

**첨부파일 스위치 주의 (ADR-009)**: `--attachments` 또는 `SEJONG_ATTACHMENTS_ENABLED=true`는 robots.txt가 금지한 첨부 경로를 요청한다.
학교(학생지원과·전산정보처) 서면 허가 전에는 운영 환경에서 켜지 않는다. 로컬 개발에서는 지도교수 승인 범위에서만 켠다.
켜도 신청 공고의 PDF만 받으며(크기 상한 20MB, `%PDF-` 확인), HWP/HWPX는 `unsupported`로 남긴다.

자격요건 스키마 원본은 `schema/eligibility.v1.schema.json`, 설계는 docs `tech/eligibility-schema-v1.md`.

## 브랜치

- `main`: 배포 기준
- `develop`: 기본 · 통합 브랜치
- 기능 작업은 `develop`에서 `feat/*` `fix/*` 브랜치를 만들어 PR로 머지한다 (GitHub Flow).
