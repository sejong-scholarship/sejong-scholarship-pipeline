"""비용 추정: 예상 + 최악(출력=max_tokens, 캐시 없음), 100K 토큰 초과 구간 단가·제외."""

import json
import pathlib

from helpers import sample_notice

from sejong_pipeline.structuring.anthropic_client import build_params
from sejong_pipeline.structuring.cost import (
    HIGH_TIER_PROMPT_TOKENS,
    MAX_OUTPUT_TOKENS,
    estimate_run,
    estimate_tokens,
    fixed_prefix_tokens,
    split_oversized,
    usage_cost,
)
from sejong_pipeline.structuring.types import LlmUsage

ROOT = pathlib.Path(__file__).parents[2]


def test_max_tokens_is_4000_and_fits_example_records():
    """예시 레코드 3개(컴팩트 JSON)의 추정 토큰은 700~820 — 4000이면 5배 가까운 여유."""
    assert MAX_OUTPUT_TOKENS == 4000 == build_params(sample_notice())["max_tokens"]
    sizes = [estimate_tokens(json.dumps(json.loads(p.read_text(encoding="utf-8")),
                                        ensure_ascii=False, separators=(",", ":")))
             for p in sorted((ROOT / "examples/records").glob("*.json"))]
    assert len(sizes) == 3 and max(sizes) * 4 < MAX_OUTPUT_TOKENS


def test_usage_cost_uses_high_tier_over_100k_prompt_tokens():
    low = LlmUsage(input=100_000, output=1_000_000)  # 정확히 100K는 기본 구간
    assert abs(usage_cost(low) - (0.10 * 0.1 + 0.50)) < 1e-9
    high = LlmUsage(input=100_001, output=1_000_000)
    assert abs(usage_cost(high) - (0.50 * 0.100001 + 2.50)) < 1e-6
    cached = LlmUsage(input=1, cache_read=100_000, output=0)  # 캐시 읽기도 프롬프트 토큰에 센다
    assert abs(usage_cost(cached) - (0.50 * 1e-6 + 0.50 * 0.1 * 0.1)) < 1e-9
    assert abs(usage_cost(high, batch=True) - usage_cost(high) / 2) < 1e-9


def test_estimate_has_expected_and_worst():
    notices = [sample_notice(f"n{i}") for i in range(10)]
    est = estimate_run(notices, batch=False)
    assert est.worst_cost_usd > est.cost_usd
    prefix = fixed_prefix_tokens()
    # 최악: 캐시 없음(고정 부분도 건마다 전액) + 출력 = max_tokens
    user = est.input_tokens - prefix * 10
    expect = (est.input_tokens * 0.10 + 10 * MAX_OUTPUT_TOKENS * 0.50) / 1e6
    assert abs(est.worst_cost_usd - expect) < 1e-9 and user > 0
    batch = estimate_run(notices, batch=True)
    assert abs(batch.worst_cost_usd - est.worst_cost_usd / 2) < 1e-9
    text = "\n".join(est.lines())
    assert "예상 비용" in text and "최악" in text


def test_oversized_notice_is_excluded_and_listed():
    big = sample_notice("big", body_text="가" * (HIGH_TIER_PROMPT_TOKENS + 1))
    small = sample_notice("small")
    kept, excluded = split_oversized([small, big])
    assert [n.id for n in kept] == ["small"]
    assert [e.notice.id for e in excluded] == ["big"]
    assert excluded[0].tokens > HIGH_TIER_PROMPT_TOKENS
    # 제외 뒤의 추정에는 큰 공고가 들어가지 않는다
    assert estimate_run(kept, batch=True).count == 1
