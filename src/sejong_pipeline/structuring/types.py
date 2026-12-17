"""구조화 파이프라인 공용 자료형."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

# notices.source → 레코드 source.type (스키마 §4, §8)
RECORD_SOURCE_TYPE = {"sejong_board": "sejong_board", "kosaf_api": "kosaf_csv", "manual": "manual"}


@dataclass(frozen=True)
class NoticeAttachmentText:
    name: str
    text: str


@dataclass(frozen=True)
class Notice:
    """구조화할 공고 1건 (`notices` 행에서 필요한 부분)."""

    id: str  # notices.id (배치 custom_id) — eval에서는 정답셋 source_id
    source: str  # sejong_board | kosaf_api | manual
    source_id: str
    title: str
    body_text: str
    posted_on: date | None = None
    url: str | None = None
    organization: str | None = None
    attachments: tuple[NoticeAttachmentText, ...] = ()
    content_hash: str | None = None  # DB에서 읽은 시점의 해시 — 저장할 때 원문이 바뀌지 않았는지 확인

    @property
    def record_source_type(self) -> str:
        return RECORD_SOURCE_TYPE.get(self.source, "manual")


@dataclass(frozen=True)
class LlmUsage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def __add__(self, other: LlmUsage) -> LlmUsage:
        return LlmUsage(self.input + other.input, self.output + other.output,
                        self.cache_read + other.cache_read, self.cache_write + other.cache_write)


@dataclass(frozen=True)
class LlmResult:
    record_json: str | None  # 모델이 낸 JSON 텍스트 (검증 전). 거절 등이면 None
    stop_reason: str | None  # end_turn | max_tokens | refusal | …
    usage: LlmUsage = field(default_factory=LlmUsage)


class StructuringClient(Protocol):
    """공고 1건을 구조화한다 (공고당 LLM 호출 1회)."""

    model: str

    def structure(self, notice: Notice) -> LlmResult: ...


class BatchClient(Protocol):
    """Message Batches (50% 할인). custom_id = `Notice.id`."""

    def submit_batch(self, notices: list[Notice]) -> str: ...

    def batch_status(self, batch_id: str) -> str:
        """`in_progress` | `canceling` | `ended`."""

    def batch_results(self, batch_id: str) -> dict[str, LlmResult]: ...
