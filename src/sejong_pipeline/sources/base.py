"""출처 공통 인터페이스.

출처별 수집기는 `list_notices()`로 목록(`NoticeRef`)을 돌려주고, `fetch_notice(ref)`로 원문
(`RawNotice`: 본문 텍스트 + 첨부파일 목록·텍스트)을 돌려준다 (PRD-001 §3).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Literal, Protocol

AttachmentKind = Literal["pdf", "hwp", "hwpx", "other"]
NoticeType = Literal["application", "result", "payment", "other"]

_KINDS: tuple[AttachmentKind, ...] = ("pdf", "hwp", "hwpx")


def attachment_kind(name: str) -> AttachmentKind:
    """파일 이름 확장자로 첨부 종류를 정한다."""
    ext = name.rsplit(".", 1)[-1].strip().lower() if "." in name else ""
    return ext if ext in _KINDS else "other"  # type: ignore[return-value]


@dataclass
class Attachment:
    name: str
    url: str
    kind: AttachmentKind
    text: str | None = None
    skipped_reason: str | None = None  # disabled | not_application | unsupported | too_large | …


@dataclass(frozen=True)
class NoticeRef:
    """목록에서 얻은 공고 1건."""

    source_type: str
    source_id: str
    url: str
    title: str
    department: str
    posted_at: date | None
    has_attachments: bool = False
    pinned: bool = False


def _normalize(text: str) -> str:
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def compute_content_hash(title: str, body_text: str, attachments: Iterable[Attachment]) -> str:
    """제목 + 본문 + (텍스트를 뽑은) 첨부의 이름·텍스트. 공백 차이는 무시한다."""
    parts = [_normalize(title), _normalize(body_text)]
    for a in attachments:
        if a.text is not None:
            parts += [f"[첨부] {a.name}", _normalize(a.text)]
    return hashlib.sha256("\n\x00\n".join(parts).encode("utf-8")).hexdigest()


@dataclass
class RawNotice:
    """수집 원문. `content_hash`는 생성 시 계산한다."""

    source_type: str
    source_id: str
    url: str
    title: str
    department: str
    posted_at: date | None
    body_text: str
    attachments: list[Attachment] = field(default_factory=list)
    fetched_at: datetime | None = None
    content_hash: str = ""
    # 출처가 직접 정하는 분류. 없으면(None) 제목 규칙(classify)으로 정한다.
    notice_type: NoticeType | None = None
    # 저장은 하되 학생에게 보이지 않게 둘 사유 (예: 'not_target'). 저장소가 status=hidden으로 옮긴다.
    hidden_reason: str | None = None

    def __post_init__(self) -> None:
        self.refresh_hash()

    def refresh_hash(self) -> None:
        self.content_hash = compute_content_hash(self.title, self.body_text, self.attachments)

    def strip_nul(self) -> None:
        """PostgreSQL text는 NUL(`\\x00`)을 못 담는다 — 제목·본문·첨부 텍스트에서 지우고 해시를 갱신."""
        clean = lambda v: v.replace("\x00", "") if isinstance(v, str) else v
        self.title, self.body_text, self.department, self.url = (
            clean(self.title), clean(self.body_text), clean(self.department), clean(self.url))
        for a in self.attachments:
            a.name, a.url, a.text = clean(a.name), clean(a.url), clean(a.text)
        self.refresh_hash()

    def to_dict(self) -> dict:
        d = asdict(self)
        d["posted_at"] = self.posted_at.isoformat() if self.posted_at else None
        d["fetched_at"] = self.fetched_at.isoformat() if self.fetched_at else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> RawNotice:
        n = cls(
            source_type=d["source_type"], source_id=d["source_id"], url=d["url"],
            title=d["title"], department=d.get("department", ""),
            posted_at=date.fromisoformat(d["posted_at"]) if d.get("posted_at") else None,
            body_text=d["body_text"],
            attachments=[Attachment(**a) for a in d.get("attachments", [])],
            fetched_at=datetime.fromisoformat(d["fetched_at"]) if d.get("fetched_at") else None,
            notice_type=d.get("notice_type"), hidden_reason=d.get("hidden_reason"),
        )
        return n


class SourceError(Exception):
    """출처 설정·응답 문제 (인증키 없음·거부, 응답 형식 오류 등). 메시지에는 비밀값을 넣지 않는다."""


class Source(Protocol):
    source_type: str

    def list_notices(self, *, since: date | None = None,
                     max_pages: int | None = None) -> Iterable[NoticeRef]: ...

    def fetch_notice(self, ref: NoticeRef) -> RawNotice: ...
