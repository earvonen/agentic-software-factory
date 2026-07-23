from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)


def notify_handoff(url: str, payload: dict[str, Any], timeout_seconds: float = 10.0) -> bool:
    """Best-effort POST JSON to a downstream agent handoff endpoint. Never raises."""
    target = (url or "").strip()
    if not target:
        logger.debug("Handoff notify skipped: empty URL")
        return False
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if 200 <= int(status) < 300:
                logger.info("Handoff notify ok (%s) → %s payload=%s", status, target, payload)
                return True
            logger.warning(
                "Handoff notify unexpected status %s → %s payload=%s",
                status,
                target,
                payload,
            )
            return False
    except urllib.error.HTTPError as e:
        logger.warning(
            "Handoff notify HTTP %s → %s payload=%s: %s",
            e.code,
            target,
            payload,
            e.reason,
        )
        return False
    except Exception:
        logger.exception("Handoff notify failed → %s payload=%s", target, payload)
        return False
