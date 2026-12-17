"""`schema/eligibility.v1.schema.json` → `schema/eligibility.v1.llm.schema.json` 생성.

    uv run python scripts/gen_llm_schema.py          # 파일 갱신
    uv run python scripts/gen_llm_schema.py --check  # 최신이 아니면 종료 코드 1 (CI)
"""

import sys

from sejong_pipeline.schema.validate import load_schema
from sejong_pipeline.structuring.llm_schema import (
    LLM_SCHEMA_PATH,
    build_llm_schema,
    dump_llm_schema,
)


def main(argv: list[str]) -> int:
    text = dump_llm_schema(build_llm_schema(load_schema("eligibility")))
    if "--check" in argv:
        current = LLM_SCHEMA_PATH.read_text(encoding="utf-8") if LLM_SCHEMA_PATH.exists() else ""
        if current != text:
            print(f"{LLM_SCHEMA_PATH} 이(가) 최신이 아니다: uv run python scripts/gen_llm_schema.py",
                  file=sys.stderr)
            return 1
        print("LLM 스키마 최신")
        return 0
    LLM_SCHEMA_PATH.write_text(text, encoding="utf-8")
    print(f"쓴 파일: {LLM_SCHEMA_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
