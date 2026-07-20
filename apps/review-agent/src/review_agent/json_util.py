from __future__ import annotations

import json
import re
from typing import Any

_THINK_BLOCK = re.compile(
    r"<(?:think|thinking)\b[^>]*>[\s\S]*?</(?:think|thinking)>",
    re.IGNORECASE,
)


def _strip_think_blocks(text: str) -> str:
    """Remove model chain-of-thought wrappers that often contain brace-heavy code."""
    return _THINK_BLOCK.sub("", text).strip()


def _iter_json_values(text: str) -> list[Any]:
    """Decode top-level JSON values found in text (skip nested starts inside a match)."""
    decoder = json.JSONDecoder()
    values: list[Any] = []
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "{[":
            if any(start <= i < end for start, end in spans):
                i += 1
                continue
            try:
                obj, end = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                i += 1
                continue
            values.append(obj)
            spans.append((i, end))
            i = end
            continue
        i += 1
    return values


def parse_json_loose(text: str) -> Any:
    """
    Parse JSON from model or MCP text that may include fences, prose, or think blocks.

    Prefer a fenced ```json``` block when present. Otherwise decode top-level JSON values
    via ``JSONDecoder.raw_decode`` (avoids ``find('{')``/``rfind('}')`` picking braces
    inside code samples in the same reply).
    """
    text = _strip_think_blocks(text.strip() if text else "")
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.I)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except json.JSONDecodeError:
            pass

    candidates = _iter_json_values(text)
    if not candidates:
        return None

    # Prefer review-style verdict objects when present in mixed replies.
    for obj in reversed(candidates):
        if isinstance(obj, dict) and "addresses_spec" in obj:
            return obj
    for obj in reversed(candidates):
        if isinstance(obj, dict) and "issues" in obj:
            return obj
    return candidates[-1]
