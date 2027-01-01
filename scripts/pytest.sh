#!/bin/bash
set -euo pipefail
if [[ "${CI:-}" == "" ]]; then
  . "$(dirname "$0")/global_variables.sh"
fi

export UV_NO_SYNC=true
# -vv crashes pytest-sugar with pytest 9.2, so stay at -v or below.
uv run --active pytest test -v \
-n 5 \
--cov="$PACKAGE_DIR" --cov-branch \
--cov-report=xml --cov-report=html \
--junitxml=junit.xml -o junit_family=legacy \
--timeout=30 --session-timeout=600