"""토큰·비용 추정 (로컬 계산, API 호출 없음)과 실제 usage 비용.

단가 (Haiku 5.5, 1M 토큰당 USD): 입력 $0.10, 출력 $0.50. 캐시 읽기 = 입력 × 0.1, 캐시 쓰기 =
입력 × 1.25 (5분 캐시 표준 배율 — 계약에 없는 가정), Message Batches = 전체 × 0.5.

토큰 수 추정: 한글·한자 등 CJK 문자 1글자 ≈ 1토큰, 공백 ≈ 0.25, 그 밖(영문·숫자·기호) ≈ 0.3. 실제 토크나이저보다
넉넉하게 잡은 값이다 (안전장치는 비용을 낮게 어림하지 않는 쪽이 맞다). 출력은 건당 상한 가정
`OUTPUT_TOKENS_PER_NOTICE`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

from sejong_pipeline.structuring.llm_schema import load_llm_schema
from sejong_pipeline.structuring.prompt import build_system_prompt, build_user_message
from sejong_pipeline.structuring.types import LlmUsage, Notice

INPUT_USD_PER_MTOK = 0.10
OUTPUT_USD_PER_MTOK = 0.50
CACHE_READ_FACTOR = 0.1
CACHE_WRITE_FACTOR = 1.25
BATCH_FACTOR = 0.5

OUTPUT_TOKENS_PER_NOTICE = 3000  # 건당 출력 상한 가정 (레코드 JSON + 낮은 effort의 생각 토큰)
MAX_OUTPUT_TOKENS = 8000  # 요청의 max_tokens (넘으면 truncated)
USER_OVERHEAD_TOKENS = 30


def estimate_tokens(text: str) -> int:
    cjk = other = spaces = 0
    for ch in text:
        if ch.isspace():
            spaces += 1
        elif ord(ch) >= 0x1100:
            cjk += 1
        else:
            other += 1
    return math.ceil(cjk + other * 0.3 + spaces * 0.25)


def fixed_prefix_tokens() -> int:
    """캐시되는 고정 부분: 시스템 지시문 + 출력 스키마."""
    return (estimate_tokens(build_system_prompt())
            + estimate_tokens(json.dumps(load_llm_schema(), ensure_ascii=False)))


def usage_cost(usage: LlmUsage, *, batch: bool = False) -> float:
    """실제 usage의 비용(USD). usage.input은 캐시 읽기·쓰기를 뺀 입력 토큰이다."""
    per = INPUT_USD_PER_MTOK / 1_000_000
    cost = (usage.input * per + usage.cache_read * per * CACHE_READ_FACTOR
            + usage.cache_write * per * CACHE_WRITE_FACTOR
            + usage.output * OUTPUT_USD_PER_MTOK / 1_000_000)
    return cost * (BATCH_FACTOR if batch else 1.0)


@dataclass(frozen=True)
class Estimate:
    count: int
    input_tokens: int  # 전체 입력 (고정 부분 × 건수 + 공고 본문)
    output_tokens: int
    cost_usd: float
    batch: bool

    def lines(self) -> list[str]:
        mode = "Batch(50% 할인)" if self.batch else "일반 호출"
        return [f"대상 {self.count}건 · {mode}",
                f"예상 입력 토큰 {self.input_tokens:,} · 예상 출력 토큰 {self.output_tokens:,}",
                f"예상 비용 약 ${self.cost_usd:.4f}"]


def estimate_run(notices: list[Notice], *, batch: bool) -> Estimate:
    n = len(notices)
    if n == 0:
        return Estimate(0, 0, 0, 0.0, batch)
    prefix = fixed_prefix_tokens()
    user = [estimate_tokens(build_user_message(x)) + USER_OVERHEAD_TOKENS for x in notices]
    usage = LlmUsage(input=sum(user), output=n * OUTPUT_TOKENS_PER_NOTICE,
                     cache_read=prefix * (n - 1), cache_write=prefix)
    return Estimate(n, prefix * n + sum(user), usage.output, usage_cost(usage, batch=batch), batch)
