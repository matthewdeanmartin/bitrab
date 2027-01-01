#!/bin/bash
set -euo pipefail

if [[ "${CI:-}" == "" ]]; then
  . "$(dirname "$0")/global_variables.sh"
fi

export UV_NO_SYNC=true
uv run --active interrogate "$PACKAGE_DIR" --quiet --fail-under 72
uv run --active codespell README.md CHANGELOG.md "$PACKAGE_DIR" docs/*.md docs/developer --ignore-words=private_dictionary.txt
uv run --active kaclm validate
uv run --active metametameta sync-check
