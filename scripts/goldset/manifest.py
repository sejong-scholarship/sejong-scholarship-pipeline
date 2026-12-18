"""`eval/goldset/manifest.csv` 갱신. 출처별로 행을 통째로 바꾸고 다른 출처 행은 그대로 둔다."""

import csv
import pathlib

MANIFEST = pathlib.Path(__file__).resolve().parents[2] / "eval/goldset/manifest.csv"
FIELDS = ["source", "source_id", "title", "url_or_row", "posted", "category_guess", "reason"]
SOURCE_ORDER = {"sejong_board": 0, "kosaf_csv": 1}


def write_manifest_rows(source: str, rows: list[dict], manifest: pathlib.Path | None = None) -> None:
    MANIFEST_ = manifest or MANIFEST
    kept = []
    if MANIFEST_.exists():
        with MANIFEST_.open(encoding="utf-8", newline="") as f:
            kept = [r for r in csv.DictReader(f) if r["source"] != source]
    merged = sorted(kept + rows, key=lambda r: (SOURCE_ORDER.get(r["source"], 9),
                                                r["posted"], r["source_id"]))
    MANIFEST_.parent.mkdir(parents=True, exist_ok=True)
    with MANIFEST_.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows(merged)


def read_manifest_rows(source: str) -> list[dict]:
    """manifest.csv에서 한 출처의 행을 읽는다 (없으면 빈 목록)."""
    if not MANIFEST.exists():
        return []
    with MANIFEST.open(encoding="utf-8", newline="") as f:
        return [r for r in csv.DictReader(f) if r["source"] == source]
