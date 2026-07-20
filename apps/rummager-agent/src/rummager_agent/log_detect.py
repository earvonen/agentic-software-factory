"""Pure log sniffing / fingerprint helpers (no Kubernetes or Llama Stack deps)."""

from __future__ import annotations

import re


def log_has_error_indicators(
    log_text: str,
    substrings: list[str],
    regex: re.Pattern[str] | None,
) -> bool:
    if not log_text.strip():
        return False
    if regex is not None and regex.search(log_text):
        return True
    lower = log_text.lower()
    for s in substrings:
        t = s.strip()
        if not t:
            continue
        if t.lower() in lower:
            return True
    return False


def excerpt_for_fingerprint(log_text: str, max_chars: int = 12000) -> str:
    """Stable-ish excerpt for deduplication (tail of log)."""
    t = log_text.strip()
    if len(t) <= max_chars:
        return t
    return t[-max_chars:]
