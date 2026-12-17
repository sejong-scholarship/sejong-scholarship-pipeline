"""실제 usage 누적 로그 `data/llm-usage.jsonl` (`collection_runs`가 아닌 로컬 파일, 커밋 안 함)."""

from __future__ import annotations

import json
import pathlib
from datetime import UTC, datetime

from sejong_pipeline.structuring.cost import usage_cost
from sejong_pipeline.structuring.types import LlmUsage

DEFAULT_PATH = pathlib.Path("data/llm-usage.jsonl")


def append(path: pathlib.Path, *, notice_id: str, model: str, usage: LlmUsage, mode: str,
           mock: bool, note: str = "") -> float:
    """한 건의 usage를 한 줄로 덧붙이고 그 비용(USD, mock이면 0)을 돌려준다."""
    cost = 0.0 if mock else usage_cost(usage, batch=(mode == "batch"))
    entry = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "notice_id": notice_id,
             "model": model, "mode": mode, "mock": mock, "input": usage.input,
             "output": usage.output, "cache_read": usage.cache_read,
             "cache_write": usage.cache_write, "cost_usd": round(cost, 6)}
    if note:
        entry["note"] = note
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return cost


def totals(path: pathlib.Path, *, include_mock: bool = False) -> dict:
    """누적 합계 (기본은 실제 호출분만)."""
    t = {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0}
    if not path.exists():
        return t
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        if e.get("mock") and not include_mock:
            continue
        t["calls"] += 1
        for k in ("input", "output", "cache_read", "cache_write"):
            t[k] += e[k]
        t["cost_usd"] += e["cost_usd"]
    t["cost_usd"] = round(t["cost_usd"], 6)
    return t
