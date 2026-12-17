"""클라이언트 선택: `LLM_MOCK`이 참이면 가짜, 아니면 실제 (API 키는 그때만 읽는다)."""

from __future__ import annotations

import os
import pathlib

from sejong_pipeline.collect import env_flag
from sejong_pipeline.collect.__main__ import read_env_value
from sejong_pipeline.structuring.mock import MockClient

MOCK_ENV = "LLM_MOCK"
KEY_ENV = "ANTHROPIC_API_KEY"
STRUCTURED_ENV = "LLM_STRUCTURED_OUTPUT"  # 기본 false(JSON 모드: output_config.format 없이 프롬프트로만 JSON 요청). true면 구조화 출력


class MissingApiKey(RuntimeError):
    pass


def is_mock(env_file: pathlib.Path) -> bool:
    """환경변수가 먼저, 없으면 `.env`의 `LLM_MOCK` 한 줄만."""
    raw = os.environ.get(MOCK_ENV)
    if raw is None:
        raw = read_env_value(env_file, MOCK_ENV)
    return env_flag(raw)


def structured_output(env_file: pathlib.Path) -> bool:
    """`LLM_STRUCTURED_OUTPUT` (환경변수 → `.env` 한 줄). 없거나 비면 false(JSON 모드), 참 값이면 true."""
    raw = os.environ.get(STRUCTURED_ENV)
    if raw is None:
        raw = read_env_value(env_file, STRUCTURED_ENV)
    if raw is None or not raw.strip():
        return False  # 구조화 출력은 스키마가 커서 API가 거부함(2026-12-17 확인) → 기본은 JSON 모드
    return env_flag(raw)


def make_client(env_file: pathlib.Path, state_dir: pathlib.Path):
    """`(client, mock 여부)`. 실제 클라이언트에 필요한 키는 mock이 아닐 때만 읽고, 출력하지 않는다.

    CLI는 `--dry-run`·`--yes` 확인을 모두 통과한 뒤에만 부른다 (그 전에는 키도 읽지 않는다)."""
    if is_mock(env_file):
        return MockClient(state_dir=state_dir), True
    key = os.environ.get(KEY_ENV) or read_env_value(env_file, KEY_ENV)
    if not key:
        raise MissingApiKey(f"{KEY_ENV}가 없다 — 환경변수나 .env에 넣는다 (.env.example 참고)")
    from sejong_pipeline.structuring.anthropic_client import AnthropicClient

    return AnthropicClient(api_key=key, structured=structured_output(env_file)), False
