"""JSON helpers that return text."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


def loads(data: str | bytes | bytearray | memoryview) -> Any:
    """Deserialize JSON text or UTF-8 bytes."""
    return json.loads(bytes(data) if isinstance(data, memoryview) else data)


def dumps(obj: Any, *, default: Callable[[Any], Any] | None = None, indent: int | None = None) -> str:
    """Serialize *obj* to text."""
    return json.dumps(obj, default=default, indent=indent, ensure_ascii=False)
