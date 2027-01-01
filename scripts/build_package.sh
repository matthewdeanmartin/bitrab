#!/bin/bash

if [[ "${CI:-}" == "" ]]; then
  . "$(dirname "$0")/global_variables.sh"
fi

rm -rf dist
uv run hatch build
