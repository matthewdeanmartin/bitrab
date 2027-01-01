#!/bin/bash
set -euo pipefail

if [[ "${CI:-}" == "" ]]; then
  . "$(dirname "$0")/global_variables.sh"
fi

export UV_NO_SYNC=true
uv run --active ruff check .
uv run --active isort --check-only .
uv run --active black --check "$PACKAGE_DIR" test
uv run --active pylint "$PACKAGE_DIR" --fail-under 10
