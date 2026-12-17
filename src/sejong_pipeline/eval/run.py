"""정답셋 원문(.txt)을 구조화해 예측 JSON을 저장한다 (`eval run`). 비용 안전장치는 `structure` CLI와 같다."""

from __future__ import annotations

import csv
import json
import pathlib
from datetime import date

from sejong_pipeline.structuring.postprocess import Outcome
from sejong_pipeline.structuring.types import Notice

SOURCE_DIRS = {"sejong_board": "sejong_board", "kosaf_csv": "kosaf_api"}  # 폴더 → notices.source


def load_goldset(goldset: pathlib.Path) -> list[Notice]:
    """`<goldset>/<폴더>/<source_id>.txt` → Notice (제목·게시일은 manifest.csv, 없으면 첫 줄)."""
    manifest: dict[tuple[str, str], dict] = {}
    mpath = goldset / "manifest.csv"
    if mpath.exists():
        with mpath.open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                manifest[(row["source"], row["source_id"])] = row
    notices = []
    for folder, source in SOURCE_DIRS.items():
        for txt in sorted((goldset / folder).glob("*.txt")):
            text = txt.read_text(encoding="utf-8")
            row = manifest.get((folder, txt.stem), {})
            first = text.strip().splitlines()[0] if text.strip() else txt.stem
            posted = row.get("posted") or ""
            url = row.get("url_or_row") or ""
            notices.append(Notice(
                id=txt.stem, source=source, source_id=txt.stem, title=row.get("title") or first,
                body_text=text, posted_on=date.fromisoformat(posted) if posted else None,
                url=url if url.startswith("http") else None))
    return notices


class FileSink:
    """`handle` 콜백: 성공한 레코드를 `<out>/<source_id>.json`으로 저장하고 실행 통계를 모은다."""

    def __init__(self, out: pathlib.Path):
        self.out = out
        self.failures: dict[str, str] = {}
        self.stats: dict[str, dict] = {}
        out.mkdir(parents=True, exist_ok=True)

    def __call__(self, notice: Notice, outcome: Outcome) -> str:
        self.stats[notice.id] = {"quotes_total": outcome.quotes_total,
                                 "quotes_failed": outcome.quotes_failed,
                                 "moved": outcome.moved}
        if not outcome.ok:
            self.failures[notice.id] = f"{outcome.reason}: {outcome.detail}"
            return "failed"
        (self.out / f"{notice.id}.json").write_text(
            json.dumps(outcome.record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return "saved"

    def write_run_file(self, *, model: str, mock: bool, summary) -> None:
        u = summary.usage
        (self.out / "_run.json").write_text(json.dumps({
            "model": model, "mock": mock, "counts": dict(summary.counts),
            "quotes_total": sum(s["quotes_total"] for s in self.stats.values()),
            "quotes_failed": sum(s["quotes_failed"] for s in self.stats.values()),
            "failures": self.failures, "per_notice": self.stats,
            "usage": {"input": u.input, "output": u.output, "cache_read": u.cache_read,
                      "cache_write": u.cache_write}, "cost_usd": round(summary.cost_usd, 6),
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
