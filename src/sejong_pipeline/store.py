"""수집 원문 저장소와 변경 감지.

DB 스키마 소유(ADR-004)가 정해지기 전이라 지금은 로컬 파일 저장소만 둔다:
`<root>/<source_type>/<source_id>.json` (기본 root `data/raw`, gitignore) + `<root>/runs/*.json`.
수집 로직은 `NoticeStore` 인터페이스만 쓰므로 나중에 DB 구현으로 바꿔 끼운다.
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import replace
from datetime import datetime
from typing import Literal, Protocol

from sejong_pipeline.sources.base import RawNotice

ChangeStatus = Literal["new", "changed", "unchanged"]
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def detect_change(previous: RawNotice | None, current: RawNotice) -> ChangeStatus:
    if previous is None:
        return "new"
    return "unchanged" if previous.content_hash == current.content_hash else "changed"


def carry_over_attachments(previous: RawNotice | None, current: RawNotice) -> RawNotice:
    """이번 실행에서 첨부를 받지 않았으면(스위치 꺼짐) 이전에 뽑아 둔 같은 URL 첨부 텍스트를 잇는다.

    스위치를 껐다는 이유만으로 첨부 텍스트가 사라지거나 `changed`로 잡히지 않게 한다.
    """
    if previous is None:
        return current
    prev_by_url = {a.url: a for a in previous.attachments if a.text is not None}
    atts = []
    for a in current.attachments:
        old = prev_by_url.get(a.url)
        if a.skipped_reason == "disabled" and old is not None:
            atts.append(replace(a, text=old.text, skipped_reason=old.skipped_reason))
        else:
            atts.append(a)
    merged = replace(current, attachments=atts)
    merged.refresh_hash()
    return merged


class NoticeStore(Protocol):
    def get(self, source_type: str, source_id: str) -> RawNotice | None: ...

    def known_ids(self, source_type: str) -> set[str]: ...

    def save(self, notice: RawNotice, *, change: ChangeStatus, notice_type: str) -> None: ...

    def touch(self, source_type: str, source_id: str, checked_at: datetime) -> None: ...

    def record_run(self, run: dict) -> None: ...


class FileNoticeStore:
    def __init__(self, root: pathlib.Path):
        self.root = pathlib.Path(root)

    def _path(self, source_type: str, source_id: str) -> pathlib.Path:
        if not (_SAFE_ID.match(source_type) and _SAFE_ID.match(source_id)) or ".." in source_id:
            raise ValueError(f"잘못된 식별자: {source_type}/{source_id}")
        return self.root / source_type / f"{source_id}.json"

    def _read(self, path: pathlib.Path) -> dict | None:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def _write(self, path: pathlib.Path, record: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def get(self, source_type: str, source_id: str) -> RawNotice | None:
        record = self._read(self._path(source_type, source_id))
        return RawNotice.from_dict(record["notice"]) if record else None

    def known_ids(self, source_type: str) -> set[str]:
        folder = self.root / source_type
        return {p.stem for p in folder.glob("*.json")} if folder.exists() else set()

    def save(self, notice: RawNotice, *, change: ChangeStatus, notice_type: str) -> None:
        path = self._path(notice.source_type, notice.source_id)
        old = self._read(path)
        fetched = notice.fetched_at.isoformat() if notice.fetched_at else None
        history = list(old.get("previous_hashes", [])) if old else []
        if old and old["notice"]["content_hash"] != notice.content_hash:
            history.append(old["notice"]["content_hash"])
        self._write(path, {
            "status": "collected",  # PRD-001: 구조화(PRD-002) 대기
            "change": change,
            "notice_type": notice_type,
            "first_collected_at": old["first_collected_at"] if old else fetched,
            "last_checked_at": fetched,
            "previous_hashes": history,
            "notice": notice.to_dict(),
        })

    def touch(self, source_type: str, source_id: str, checked_at: datetime) -> None:
        path = self._path(source_type, source_id)
        record = self._read(path)
        if record is not None:
            record["last_checked_at"] = checked_at.isoformat()
            self._write(path, record)

    def record_run(self, run: dict) -> None:
        stamp = run["started_at"].replace(":", "").replace("+", "_")
        self._write(self.root / "runs" / f"{stamp}-{run['source']}.json", run)
