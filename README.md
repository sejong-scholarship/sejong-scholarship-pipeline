# sejong-scholarship-pipeline

장학 공고 수집 · 첨부파일 파싱 · LLM 자격요건 구조화 (Python)

설계 문서는 [sejong-scholarship-docs](https://github.com/sejong-scholarship/sejong-scholarship-docs)를 참고한다.

## 시작하기

```bash
uv sync
uv run pytest
```

자격요건 스키마 원본은 `schema/eligibility.v1.schema.json`, 설계는 docs `tech/eligibility-schema-v1.md`.

## 브랜치

- `main`: 배포 기준
- `develop`: 기본 · 통합 브랜치
- 기능 작업은 `develop`에서 `feat/*` `fix/*` 브랜치를 만들어 PR로 머지한다 (GitHub Flow).
