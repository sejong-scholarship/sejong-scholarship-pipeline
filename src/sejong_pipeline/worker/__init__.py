"""수집 실행 워커 (ADR-010).

관리자 화면 버튼(BE)과 자동 실행 시각(`collection_schedules`)이 `collection_runs`에 넣은 요청을
가져가 `run_collection()`으로 실행하고 진행·결과를 같은 행에 기록한다. 사람이 자기 PC에서
`uv run python -m sejong_pipeline.worker`로 켜 둔다 — 세종대 요청은 그 PC에서 나간다.

- `db`: 가져가기(`claim_next_run`) · 멈춘 실행 정리 · 진행/결과 쓰기
- `run`: 옵션 변환 · 실행 1건 (`execute_run`)
- `schedule`: 자동 실행 슬롯 → 요청 추가 (`enqueue_due_schedules`)
"""

from sejong_pipeline.worker.db import Run, claim_next_run, reap_stale_runs
from sejong_pipeline.worker.run import execute_run, to_collect_options
from sejong_pipeline.worker.schedule import enqueue_due_schedules, latest_slot

__all__ = ["Run", "claim_next_run", "enqueue_due_schedules", "execute_run", "latest_slot",
           "reap_stale_runs", "to_collect_options"]
