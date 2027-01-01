"""TOML loading: rtoml when the ``fast`` extra is installed, otherwise the standard library."""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from rtoml import loads
except ImportError:
    from tomllib import loads  # type: ignore[assignment]


def load_file(file_path: Path) -> dict[str, Any]:
    """Load a TOML file, returning an empty dict when it cannot be read or parsed."""
    try:
        data: dict[str, Any] = loads(file_path.read_text(encoding="utf-8"))
        return data
    except (OSError, ValueError):
        return {}
