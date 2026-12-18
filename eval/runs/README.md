# 정답셋 평가 실행 기록

회차마다 폴더 하나: 예측 JSON(`<source_id>.json`), 실행 통계(`_run.json`: 모델·토큰·비용·실패), 채점 결과(`_score.txt` 사람용, `_score.json` 그래프·표용).
회차 비교 요약은 docs `process/accuracy-log.md`.

채점 다시 하기: `uv run python -m sejong_pipeline.eval score --labels eval/goldset --pred eval/runs/<폴더> --json eval/runs/<폴더>/_score.json`
