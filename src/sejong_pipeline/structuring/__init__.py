"""공고 자격요건 LLM 구조화 (docs `tech/structuring.md`, ADR-005).

테스트·CI·에이전트는 `LLM_MOCK=true`로만 돈다. 실제 호출은 사람이 CLI(`python -m
sejong_pipeline.structure`)로만 한다.
"""

MODEL = "claude-haiku-5-5"  # 날짜 접미사 없는 별칭 그대로 (ADR-005)
