#!/usr/bin/env bash
set -euo pipefail
uv run datamodel-codegen --input schema/eligibility.v1.schema.json --input-file-type jsonschema \
  --output src/sejong_pipeline/schema/models.py --output-model-type pydantic_v2.BaseModel \
  --use-title-as-name --use-annotated --field-constraints --disable-timestamp \
  --target-python-version 3.13
