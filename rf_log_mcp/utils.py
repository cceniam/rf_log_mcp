"""Shared pure helper utilities used across views and analysis modules."""

from __future__ import annotations

import json
import re
from typing import Any

_NORMAL_KEYWORD_RE = re.compile(r"[\s_]+")


def estimate_tokens(payload: dict[str, Any]) -> int:
    return max(1, len(json.dumps(payload, ensure_ascii=False)) // 4)


def truncate_text(value: str | None, max_chars: int) -> str | None:
    if value is None or len(value) <= max_chars:
        return value
    if max_chars <= 3:
        return value[:max_chars]
    return f"{value[: max_chars - 3]}..."


def normalize_keyword_name(value: str) -> str:
    return _NORMAL_KEYWORD_RE.sub("", value).casefold()
