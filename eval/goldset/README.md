# 정답셋 (자격요건 라벨)

LLM 자격요건 추출 정확도를 재는 기준. 라벨링 기준은 docs `process/labeling-guide.md`, 채점 기준은 docs `tech/eligibility-schema-v1.md` §9.

```
eval/goldset/
├─ manifest.csv                  원문 목록 (출처, source_id, 제목, URL/행번호, 게시일, 구분 추정, 선택 이유)
├─ sejong_board/<articleNo>.txt  세종대 장학 게시판 본문 (25건)
├─ kosaf_csv/<번호>.txt          한국장학재단 학자금지원정보 CSV 행 (50건)
└─ */<source_id>.json            라벨 (사람이 라벨링 도구로 단다, 5필드 형식 `goldset-label`)
```

- 원문 `.txt`는 수집 스크립트가 만든다. 손으로 고치지 않는다.
- 라벨은 `<source_id>.json`으로 `.txt` 옆에 둔다. 형식은 `schema/goldset-label.v1.schema.json`(`label_version: "1"`): 채점 5필드(학년·학과·성적·소득분위·신청기간)만 담는다.
  - `conditions`: 채점 대상 타입 조건을 빠짐없이 (`grade_level`·`completed_semesters`·`department`·`gpa`·`percentile_score`·`credits`·`income`, `overrides` 포함). `schedule`: 첫 단계 `start`와 `is_deadline` 단계 `end`. 모든 조건·단계에 `evidence.quote`(원문 부분 문자열, 공백뿐인 quote는 거부).
  - `none`: 원문에 없다고 확인한 필드(`grade`·`department`·`grades`·`income`·`schedule`). 필드마다 조건이 있거나 `none`에 있어야 완료이고, `none`에 든 필드에 조건·일정(시작일만 있는 단계 포함)이 있으면 오류.
  - `notice_type`이 `application`이 아니면 조건·일정 없이 저장하고 표본에서 교체한다.
  - 라벨링 도구(`python -m sejong_pipeline.label serve`)로 단다. 전체 스키마 라벨(`label_version` 없음)은 도구에서 읽기 전용이다.
- `manifest.csv`의 `category_guess`는 제목·추천 여부로 추정한 값이다. 라벨의 `category`는 원문을 보고 다시 정한다.

## 검증

```bash
uv run python -m sejong_pipeline.schema.validate --kind goldset-label --check-quotes --require-complete eval/goldset
```

폴더 안 `*.json`만 검사한다 (`.txt`·`manifest.csv`·이 파일은 무시). 학과 코드가 `data/departments.json`에 없으면 실패, `--check-quotes`는 근거 `quote`가 같은 이름 `.txt`(공백 정규화 후)에 없으면 실패, `--require-complete`는 미확정 필드가 있는 라벨도 실패. 최종 보고 전 채점은 `eval score --strict`(미완료·깨진 라벨이 있으면 종료 코드 1)로 한다.

## 출처 1. 세종대 장학 게시판

- URL: https://www.sejong.ac.kr/kor/intro/notice7.do (목록 `?mode=list&articleLimit=10&article.offset=N`, 상세 `?mode=view&articleNo=ID`)
- 수집: `scripts/goldset/fetch_sejong_board.py` (`list` → `index` → `fetch`). 선택 목록은 `scripts/goldset/sejong_selection.csv`.
- robots.txt `Crawl-delay: 10` 준수: 모든 요청 사이 10.5초 이상 (`scripts/goldset/polite.py`가 마지막 요청 시각을 로그에 남겨 재실행해도 간격 유지). 첨부파일(`/_attach/`, `mode=download`)은 요청하지 않는다 (ADR-009).
- 본문: `b-view-common-wrap` 안의 본문 영역만. 첫 줄은 제목. 표는 셀을 ` | `로 이어 행마다 한 줄. 한국어 본문 뒤 영문 번역 단락은 뺐다. **첨부파일 내용은 없다.**
- 수집일: 2026-12-17
- 요청: 110회 (robots.txt 1 + 목록 81페이지 + 상세 28건 — 예비 3건 포함), 첨부파일 요청 0회
- 게시판 규모 (목록 전체, 제목 기준 추정 — `fetch_sejong_board.py`의 `classify_title`):
  - 전체 809건 (2011~2026), 신청 공고 추정 536건 (66%)
  - 2019년 이후 315건, 신청 공고 추정 238건 (76%). 나머지는 선발결과·지급안내·국가근로 등
- 표본 25건 = 교내 15 + 학교 추천형 교외 10, 2019~2026. 같은 장학이 여러 해 있으면 다른 해를 골랐다. 선택 이유는 `manifest.csv`의 `reason`, 선택 목록은 `scripts/goldset/sejong_selection.csv`
- 한계: 2022~2024년에는 교내 신청 공고가 게시판에 거의 없어(제목 기준) 교내 표본은 2019~2021·2025~2026에 몰려 있다

## 출처 2. 한국장학재단 학자금지원정보(대학생) CSV

- 공공데이터포털 데이터셋 15028252: https://www.data.go.kr/data/15028252/fileData.do (이용허락범위 제한 없음, 로그인 없이 다운로드)
- 파일: `한국장학재단_학자금지원정보(대학생)_20261110.csv` (CP949)
- 다운로드 URL: https://www.data.go.kr/cmm/cmm/fileDownload.do?atchFileId=FILE_000000007768580&fileDetailSn=1 (포털이 `selectFileDataDownload.do` 응답으로 알려 준 주소)
- 다운로드일: 2026-12-17
- SHA256: `a18d91a4dc78817ae0039216fa8101437276e2fe561c28020f8c1deef4fc6ef0`
- 원본 CSV는 커밋하지 않는다 (`.cache/goldset/kosaf_csv/`, gitignore). 다시 받으려면 `uv run python scripts/goldset/sample_kosaf_csv.py download`. 데이터가 갱신되면 SHA256이 달라지므로 표본도 달라질 수 있다.
- 표본: `sample_kosaf_csv.py sample --csv <파일>` (처음 25건), `--extend`로 이미 뽑힌 행을 빼고 같은 시드로 25건 추가 (총 50건)
  - 4년제 대학생 대상 = `대학구분`에 "4년제" **그리고** `학년구분`에 학부 학기(대학신입생·대학2학기 … 대학8학기이상)
  - 그중 `상품구분` = 장학금 (학자금 대출 상품 제외)
  - `번호` 순 정렬 후 `random.Random(20261217).sample(…, 25)`
- 행 수: 전체 1,944행 → 4년제 대학생 대상 1,238행 → 그중 장학금 1,185행 → 처음 표본 25건 + 추가 25건 (`--extend`, 2026-12-18)
- 원문 형식: `컬럼명: 값` 한 줄씩 (값 안 줄바꿈은 공백으로)
