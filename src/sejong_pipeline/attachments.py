"""첨부파일 다운로드·텍스트 추출 (ADR-009).

- 스위치 `enabled`(설정 `SEJONG_ATTACHMENTS_ENABLED`)가 꺼져 있으면 요청하지 않고
  `skipped_reason="disabled"`. 기본은 꺼짐. 학교 서면 허가 전 운영 환경에서 켜지 않는다.
- 켜져 있어도 신청 공고(`application`)의 PDF만 받는다. HWP/HWPX/기타는 `unsupported` (P2).
- robots.txt 예외(ADR-009)는 세종대 호스트(https)의 첨부에만 쓴다. 본문에 섞인 다른 호스트
  링크는 받지 않고 `external_link`.
- 크기 상한, Content-Type, 매직바이트(`%PDF-`)를 확인한다. 받은 파일은 데이터로만 다룬다.
- PDF 텍스트는 pdfplumber로 뽑고, 표는 행마다 셀을 ` | `로 잇는다 (본문 HTML과 같은 형식).
"""

from __future__ import annotations

import io
import logging
from dataclasses import replace

import httpx

from sejong_pipeline.http_client import (
    SEJONG_HOST,
    HostNotAllowed,
    PoliteClient,
    RetryableStatusError,
    TooLarge,
)
from sejong_pipeline.sources.base import Attachment

log = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
PDF_CONTENT_TYPES = {"application/pdf", "application/x-pdf", "application/octet-stream",
                     "binary/octet-stream", "application/x-download", "application/download",
                     "application/force-download", "application/unknown", ""}


def _inside(obj: dict, bbox: tuple[float, float, float, float]) -> bool:
    cx = (obj["x0"] + obj["x1"]) / 2
    cy = (obj["top"] + obj["bottom"]) / 2
    x0, top, x1, bottom = bbox
    return x0 <= cx <= x1 and top <= cy <= bottom


def pdf_to_text(data: bytes) -> str:
    """PDF → 텍스트. 페이지 안에서 위→아래 순서로 문단 줄과 표 행(` | `)을 섞는다."""
    import pdfplumber

    out: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            tables = page.find_tables()
            bboxes = [t.bbox for t in tables]
            blocks: list[tuple[float, list[str]]] = []
            for t in tables:
                rows = []
                for row in t.extract():
                    cells = [" ".join((c or "").split()) for c in row]
                    cells = [c for c in cells if c]
                    if cells:
                        rows.append(" | ".join(cells))
                blocks.append((t.bbox[1], rows))
            def outside_tables(o, bboxes=bboxes) -> bool:
                if not all(k in o for k in ("x0", "x1", "top", "bottom")):
                    return True
                return not any(_inside(o, b) for b in bboxes)

            rest = page.filter(outside_tables)
            for line in rest.extract_text_lines():
                text = " ".join(line["text"].split())
                if text:
                    blocks.append((line["top"], [text]))
            blocks.sort(key=lambda b: b[0])
            out += [line for _, lines in blocks for line in lines]
    return "\n".join(out)


class AttachmentProcessor:
    def __init__(self, client: PoliteClient, *, enabled: bool = False,
                 max_bytes: int = DEFAULT_MAX_BYTES):
        self.client = client
        self.enabled = enabled
        self.max_bytes = max_bytes

    def process(self, attachments: list[Attachment], notice_type: str) -> list[Attachment]:
        return [self._one(a, notice_type) for a in attachments]

    def _one(self, att: Attachment, notice_type: str) -> Attachment:
        if not self.enabled:
            return replace(att, skipped_reason="disabled")
        if notice_type != "application":
            return replace(att, skipped_reason="not_application")
        if att.kind != "pdf":
            return replace(att, skipped_reason="unsupported")
        u = httpx.URL(att.url)
        if u.scheme != "https" or u.host != SEJONG_HOST:
            log.warning("세종대 밖 첨부 링크는 받지 않는다: %s", att.url)
            return replace(att, skipped_reason="external_link")
        try:
            resp = self.client.get(att.url, override_robots=True, max_bytes=self.max_bytes)
        except TooLarge:
            log.warning("첨부 크기 상한 초과: %s", att.name)
            return replace(att, skipped_reason="too_large")
        except (httpx.HTTPError, RetryableStatusError, HostNotAllowed) as e:
            log.warning("첨부 다운로드 실패: %s (%s)", att.name, e)
            return replace(att, skipped_reason="download_failed")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in PDF_CONTENT_TYPES or not resp.content[:1024].lstrip().startswith(b"%PDF-"):
            log.warning("PDF가 아님: %s (Content-Type %r)", att.name, ctype)
            return replace(att, skipped_reason="not_pdf")
        try:
            text = pdf_to_text(resp.content)
        except Exception as e:  # noqa: BLE001 — pdfminer는 손상 파일에 여러 종류의 예외를 던진다
            log.warning("PDF 텍스트 추출 실패: %s (%s)", att.name, e)
            return replace(att, skipped_reason="parse_failed")
        if not text.strip():
            return replace(att, text="", skipped_reason="no_text")  # 이미지 PDF (OCR 안 함)
        return replace(att, text=text, skipped_reason=None)
