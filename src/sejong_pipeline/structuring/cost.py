"""토큰·비용 추정 (로컬 계산, API 호출 없음)과 실제 usage 비용.

단가 (Haiku 5.5, 1M 토큰당 USD): 입력 $0.10, 출력 $0.50 (프롬프트 100K 토큰 초과는 입력 $0.50,
출력 $2.50). 캐시 읽기 = 입력 × 0.1, 캐시 쓰기 = 입력 × 1.25 (5분 캐시 표준 배율 — 계약에 없는 가정), Message Batches = 전체 × 0.5.

토큰 수 추정: 한글·한자 등 CJK 문자 1글자 ≈ 1토큰, 공백 ≈ 0.25, 그 밖(영문·숫자·기호) ≈ 0.3. 실제 토크나이저보다
넉넉하게 잡은 값이다 (안전장치는 비용을 낮게 어림하지 않는 쪽이 맞다). 출력은 건당 가정
`OUTPUT_TOKENS_PER_NOTICE`. **최악 비용** = 캐시 없음 + 출력 = `MAX_OUTPUT_TOKENS` — `--max-cost-usd`는 이 값과 비교한다.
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
# 프롬프트가 100K 토큰을 넘으면 고가 단가 구간 (Haiku 5.5)
HIGH_TIER_PROMPT_TOKENS = 100_000
HIGH_INPUT_USD_PER_MTOK = 0.50
HIGH_OUTPUT_USD_PER_MTOK = 2.50
CACHE_READ_FACTOR = 0.1
CACHE_WRITE_FACTOR = 1.25
BATCH_FACTOR = 0.5

# 건당 출력 가정 (예상 비용용: 레코드 JSON + 낮은 effort의 생각 토큰). 2026-12-17 실측(한국장학재단 9건,
# JSON 모드)에서 출력 합계 30,875토큰 = 건당 평균 약 3,430토큰이었다 (생각 토큰 포함).
OUTPUT_TOKENS_PER_NOTICE = 3500
# 요청의 max_tokens = 최악 비용 계산의 출력. 넘으면 truncated. 4,000에서 9건 중 2건이 잘려(실측) 8,000으로 올렸다.
MAX_OUTPUT_TOKENS = 8000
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


def _rates(prompt_tokens: int) -> tuple[float, float]:
    """프롬프트 토큰 수에 따른 (입력, 출력) USD/토큰."""
    if prompt_tokens > HIGH_TIER_PROMPT_TOKENS:
        return HIGH_INPUT_USD_PER_MTOK / 1_000_000, HIGH_OUTPUT_USD_PER_MTOK / 1_000_000
    return INPUT_USD_PER_MTOK / 1_000_000, OUTPUT_USD_PER_MTOK / 1_000_000


def usage_cost(usage: LlmUsage, *, batch: bool = False) -> float:
    """실제 usage(호출 1건)의 비용(USD). usage.input은 캐시 읽기·쓰기를 뺀 입력 토큰이다.

    프롬프트 전체(입력+캐시 읽기+캐시 쓰기)가 100K 토큰을 넘으면 고가 단가 구간을 적용한다."""
    per_in, per_out = _rates(usage.input + usage.cache_read + usage.cache_write)
    cost = (usage.input * per_in + usage.cache_read * per_in * CACHE_READ_FACTOR
            + usage.cache_write * per_in * CACHE_WRITE_FACTOR + usage.output * per_out)
    return cost * (BATCH_FACTOR if batch else 1.0)


def prompt_tokens(notice: Notice) -> int:
    """공고 1건의 입력 토큰 추정 (고정 지시문·스키마 + 공고 본문)."""
    return fixed_prefix_tokens() + estimate_tokens(build_user_message(notice)) + USER_OVERHEAD_TOKENS


@dataclass(frozen=True)
class Excluded:
    notice: Notice
    tokens: int


def split_oversized(notices: list[Notice]) -> tuple[list[Notice], list[Excluded]]:
    """입력 추정이 100K 토큰을 넘는 공고(고가 구간)를 뺀다. `(남은 공고, 제외 목록)`."""
    kept: list[Notice] = []
    excluded: list[Excluded] = []
    for n in notices:
        t = prompt_tokens(n)
        (excluded.append(Excluded(n, t)) if t > HIGH_TIER_PROMPT_TOKENS else kept.append(n))
    return kept, excluded


@dataclass(frozen=True)
class Estimate:
    count: int
    input_tokens: int  # 전체 입력 (고정 부분 × 건수 + 공고 본문)
    output_tokens: int
    cost_usd: float  # 예상: 캐시 적용, 출력 = 건당 가정
    batch: bool
    worst_cost_usd: float = 0.0  # 최악: 캐시 없음, 출력 = max_tokens, 100K 초과는 고가 단가

    def lines(self) -> list[str]:
        mode = "Batch(50% 할인)" if self.batch else "일반 호출"
        return [f"대상 {self.count}건 · {mode}",
                f"예상 입력 토큰 {self.input_tokens:,} · 예상 출력 토큰 {self.output_tokens:,}",
                f"예상 비용 약 ${self.cost_usd:.4f}",
                (f"최악 비용 ${self.worst_cost_usd:.4f} "
                 f"(캐시 없음 · 출력 {MAX_OUTPUT_TOKENS:,}토큰 · 상한 비교는 이 값)")]


def estimate_run(notices: list[Notice], *, batch: bool) -> Estimate:
    n = len(notices)
    if n == 0:
        return Estimate(0, 0, 0, 0.0, batch)
    prefix = fixed_prefix_tokens()
    user = [estimate_tokens(build_user_message(x)) + USER_OVERHEAD_TOKENS for x in notices]
    usage = LlmUsage(input=sum(user), output=n * OUTPUT_TOKENS_PER_NOTICE,
                     cache_read=prefix * (n - 1), cache_write=prefix)
    # 예상은 한 묶음으로 계산하지 않고 건 단위 단가 구간을 따른다 (제외된 공고가 없으면 모두 기본 구간)
    worst = sum(usage_cost(LlmUsage(input=prefix + u, output=MAX_OUTPUT_TOKENS), batch=batch)
                for u in user)
    return Estimate(n, prefix * n + sum(user), usage.output, _expected_cost(prefix, user, batch),
                    batch, worst)


def _expected_cost(prefix: int, user: list[int], batch: bool) -> float:
    total = 0.0
    for i, u in enumerate(user):
        call = LlmUsage(input=u, output=OUTPUT_TOKENS_PER_NOTICE,
                        cache_read=0 if i == 0 else prefix, cache_write=prefix if i == 0 else 0)
        total += usage_cost(call, batch=batch)
    return total
