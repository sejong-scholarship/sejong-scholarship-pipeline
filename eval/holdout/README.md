# 평가 전용 세트 (holdout)

최종 정확도를 정직하게 재기 위한 세종대 장학 게시판 25건. **프롬프트·후처리·라벨링 규칙을 고칠 때 이 폴더의 원문·라벨·채점 결과를 보지 않는다.** 개선은 `eval/goldset`(75건)으로만 한다.

- 원문: `sejong_board/<articleNo>.txt`, 목록: `manifest.csv`, 라벨: `sejong_board/<articleNo>.json` (형식은 `eval/goldset/README.md`와 같다)
- 선택 목록: `scripts/goldset/sejong_holdout_selection.csv` — `eval/goldset`과 겹치는 글은 수집 스크립트가 거부한다
- 수집 (사람이, 세종대 요청 — 요청 사이 10초 이상):
  ```bash
  uv run python scripts/goldset/fetch_sejong_board.py list --max-offset 800   # 목록 (약 15분, 이미 받은 페이지는 건너뜀)
  uv run python scripts/goldset/fetch_sejong_board.py index                   # 목록 → .cache/goldset/sejong_board/index.csv (요청 없음)
  uv run python scripts/goldset/fetch_sejong_board.py fetch --selection scripts/goldset/sejong_holdout_selection.csv --out-dir eval/holdout   # 본문 25건 (약 5분)
  ```
- 채점은 최종 평가 때 한 번: `eval run --goldset eval/holdout` → `eval score --labels eval/holdout --strict`. 보고서에는 정답셋 75건과 평가 전용 25건 점수를 따로, 합친 100건 점수를 함께 적는다.
