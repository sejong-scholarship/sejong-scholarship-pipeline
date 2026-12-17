"""실제 Anthropic API 클라이언트 (공식 Python SDK `anthropic`). **사람이 CLI로 실행할 때만 쓴다.**

테스트·CI·에이전트는 `MockClient`(`LLM_MOCK=true`)만 쓴다. SDK 호출 형태는 설치된 패키지 타입에서 확인했다:
- `messages.create(model, max_tokens, system=[{type: text, text, cache_control}], messages,
  output_config={effort, format: {type: json_schema, schema}})` — `temperature` 등 샘플링 파라미터는 보내지 않는다
- 응답 `stop_reason`(`end_turn` | `max_tokens` | `refusal` …), `usage`(`input_tokens` `output_tokens`
  `cache_read_input_tokens` `cache_creation_input_tokens`)
- `messages.batches.create(requests=[{custom_id, params}])` → `.id`, `retrieve(id).processing_status`
  (`in_progress` | `canceling` | `ended`), `results(id)` → 줄마다 `{custom_id, result: {type, message|error}}`
"""

from __future__ import annotations

from typing import Any

from sejong_pipeline.structuring import MODEL
from sejong_pipeline.structuring.cost import MAX_OUTPUT_TOKENS
from sejong_pipeline.structuring.llm_schema import load_llm_schema
from sejong_pipeline.structuring.prompt import build_user_message, system_blocks
from sejong_pipeline.structuring.types import LlmResult, LlmUsage, Notice

REQUEST_TIMEOUT_SECONDS = 120.0  # 일반 호출 (무한 대기 방지)
BATCH_SUBMIT_TIMEOUT_SECONDS = 600.0  # 배치 제출은 요청 본문이 커서 더 길게
MAX_RETRIES = 1  # SDK 기본(2회)보다 줄여 실패 때 재시도 폭주·중복 과금을 막는다

EFFORT = "low"  # 추출 작업이라 생각 토큰을 줄인다. 정확도가 모자라면 medium (structuring.md)


def build_params(notice: Notice, schema: dict | None = None,
                 structured: bool = True) -> dict[str, Any]:
    """`messages.create` 인자 (배치 `params`와 같은 모양).

    `structured=False`(`LLM_STRUCTURED_OUTPUT=false`): `output_config.format`을 빼고 프롬프트로만 JSON을 요청한다."""
    output_config: dict[str, Any] = {"effort": EFFORT}
    if structured:
        output_config["format"] = {"type": "json_schema", "schema": schema or load_llm_schema()}
    return {
        "model": MODEL,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": system_blocks(structured),
        "messages": [{"role": "user", "content": build_user_message(notice)}],
        "output_config": output_config,
    }


def to_result(message: Any) -> LlmResult:
    """SDK `Message` → `LlmResult`. 거절이면 본문이 없다."""
    u = message.usage
    usage = LlmUsage(
        input=u.input_tokens or 0, output=u.output_tokens or 0,
        cache_read=getattr(u, "cache_read_input_tokens", 0) or 0,
        cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0)
    text = "".join(b.text for b in message.content if getattr(b, "type", None) == "text")
    return LlmResult(None if message.stop_reason == "refusal" else (text or None),
                     message.stop_reason, usage)


class AnthropicClient:
    """`StructuringClient` + `BatchClient`. `sdk`는 테스트에서 가짜 SDK를 넣는 자리다."""

    model = MODEL

    def __init__(self, api_key: str | None = None, sdk: Any | None = None,
                 structured: bool = True):
        if sdk is None:
            import anthropic  # 실제 클라이언트가 필요할 때만 불러온다

            sdk = anthropic.Anthropic(api_key=api_key, max_retries=MAX_RETRIES,
                                  timeout=REQUEST_TIMEOUT_SECONDS)
        self.sdk = sdk
        self._schema = load_llm_schema()
        self.structured = structured

    def structure(self, notice: Notice) -> LlmResult:
        return to_result(self.sdk.messages.create(**build_params(notice, self._schema, self.structured)))

    # --- Message Batches (50% 할인) ---
    def submit_batch(self, notices: list[Notice]) -> str:
        batch = self.sdk.messages.batches.create(requests=[
            {"custom_id": n.id, "params": build_params(n, self._schema, self.structured)} for n in notices],
            timeout=BATCH_SUBMIT_TIMEOUT_SECONDS)
        return batch.id

    def batch_status(self, batch_id: str) -> str:
        return self.sdk.messages.batches.retrieve(batch_id).processing_status

    def batch_results(self, batch_id: str) -> dict[str, LlmResult]:
        out: dict[str, LlmResult] = {}
        for item in self.sdk.messages.batches.results(batch_id):
            result = item.result
            if result.type == "succeeded":
                out[item.custom_id] = to_result(result.message)
            else:  # errored | canceled | expired — 공고 상태는 건드리지 않고 다시 시도하게 한다
                out[item.custom_id] = LlmResult(None, f"batch_{result.type}")
        return out
