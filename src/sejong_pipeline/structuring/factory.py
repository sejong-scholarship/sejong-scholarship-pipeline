"""클라이언트 선택: `LLM_MOCK`이 참이면 가짜, 아니면 실제 (API 키는 그때만 읽는다)."""

from __future__ import annotations

import os
import pathlib

from sejong_pipeline.collect import env_flag
from sejong_pipeline.collect.__main__ import read_env_value
from sejong_pipeline.structuring.mock import MockClient

MOCK_ENV = "LLM_MOCK"
KEY_ENV = "ANTHROPIC_API_KEY"


class MissingApiKey(RuntimeError):
    pass


def is_mock(env_file: pathlib.Path) -> bool:
    """환경변수가 먼저, 없으면 `.env`의 `LLM_MOCK` 한 줄만."""
    raw = os.environ.get(MOCK_ENV)
    if raw is None:
        raw = read_env_value(env_file, MOCK_ENV)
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

    return AnthropicClient(api_key=key), False
