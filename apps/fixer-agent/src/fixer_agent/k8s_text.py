"""Parse Kubernetes MCP tool output: kubectl-style tables and YAML/JSON resource docs."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import yaml

from fixer_agent.json_util import parse_json_loose

logger = logging.getLogger(__name__)

# kubectl age cells: "62s", "5m7s", "2h", "3d1h", …
_KUBECTL_AGE_RE = re.compile(
    r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$",
    re.IGNORECASE,
)


def parse_kubectl_table(text: str) -> list[dict[str, str]]:
    """
    Parse fixed-width ``kubectl get``-style tables (as returned by kubernetes-mcp
    ``resources_list`` / ``pods_list*``).
    """
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return []
    # Skip leading chatter; header has NAME or NAMESPACE as a column.
    header_idx = 0
    for i, ln in enumerate(lines):
        upper = ln.upper()
        if "NAME" in upper.split() or upper.startswith("NAMESPACE"):
            header_idx = i
            break
    header = lines[header_idx]
    if re.search(r"no resources found", header, re.I):
        return []

    cols: list[tuple[str, int]] = []
    for m in re.finditer(r"\S+", header):
        cols.append((m.group(0), m.start()))
    if not cols:
        return []

    rows: list[dict[str, str]] = []
    for line in lines[header_idx + 1 :]:
        if re.search(r"no resources found", line, re.I):
            continue
        row: dict[str, str] = {}
        for i, (name, start) in enumerate(cols):
            end = cols[i + 1][1] if i + 1 < len(cols) else max(len(line), start)
            row[name] = line[start:end].strip() if start < len(line) else ""
        if any(row.values()):
            rows.append(row)
    return rows


def parse_label_map(labels_cell: str) -> dict[str, str]:
    """Parse ``k=v,k2=v2`` (or ``<none>``) from a kubectl LABELS column."""
    s = (labels_cell or "").strip()
    if not s or s.lower() in ("<none>", "none", "<nil>"):
        return {}
    out: dict[str, str] = {}
    for part in s.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def parse_resource_document(text: str) -> Any:
    """Parse a single resource or list: JSON first, then YAML (MCP ``resources_get`` is YAML)."""
    text = (text or "").strip()
    if not text:
        return None
    data = parse_json_loose(text)
    if data is not None:
        return data
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        logger.warning("Failed to parse MCP resource document as YAML: %s", e)
        return None


def parse_kubectl_age_seconds(age: str) -> int | None:
    """Parse a kubectl duration cell (``5m7s``, ``26m``, ``2h``) to seconds."""
    s = (age or "").strip()
    if not s or s.lower() in ("<unknown>", "<none>", "<nil>", "none"):
        return None
    m = _KUBECTL_AGE_RE.fullmatch(s)
    if not m or not any(m.groups()):
        return None
    days, hours, mins, secs = (int(x) if x else 0 for x in m.groups())
    return days * 86400 + hours * 3600 + mins * 60 + secs


def completion_time_from_kubectl_cell(
    cell: str,
    *,
    now: datetime,
) -> str | None:
    """
    Turn a COMPLETIONTIME table cell into an RFC3339 UTC timestamp.

    ``kubectl get`` prints relative ages (``5m7s``), not ISO times. Convert using ``now``.
    ISO/RFC3339 cells are passed through when present.
    """
    s = (cell or "").strip()
    if not s or s.lower() in ("<unknown>", "<none>", "<nil>", "none"):
        return None
    if "T" in s or s.endswith("Z") or "+" in s[1:]:
        # Likely an absolute timestamp already.
        return s
    age_sec = parse_kubectl_age_seconds(s)
    if age_sec is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    completed = now.astimezone(timezone.utc) - timedelta(seconds=age_sec)
    # Second precision matches typical Kubernetes API timestamps.
    return completed.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def resource_list_from_mcp_text(
    text: str,
    *,
    default_namespace: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Turn MCP list-tool text into resource-like dicts when possible.

    Prefer a JSON list/dict; otherwise synthesize minimal objects from a kubectl table
    (enough for failure/pipeline/completion filters; hydrate with ``resources_get`` for full specs).
    """
    data = parse_resource_document(text)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in ("items", "resources", "data"):
            v = data.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
        if "metadata" in data or "kind" in data:
            return [data]

    rows = parse_kubectl_table(text)
    if not rows:
        if text.strip():
            logger.warning(
                "MCP list output was neither JSON nor a kubectl table (len=%s); head=%r",
                len(text),
                text[:200],
            )
        return []

    clock = now or datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for row in rows:
        name = (row.get("NAME") or "").strip()
        if not name:
            continue
        ns = (row.get("NAMESPACE") or "").strip() or (default_namespace or "")
        labels = parse_label_map(row.get("LABELS") or "")
        kind = (row.get("KIND") or "").strip() or None
        api = (row.get("APIVERSION") or "").strip() or None
        succeeded = (row.get("SUCCEEDED") or "").strip()
        reason = (row.get("REASON") or "").strip()
        pipeline = labels.get("tekton.dev/pipeline")
        uid = labels.get("tekton.dev/pipelineRunUID")  # present on TaskRuns
        obj: dict[str, Any] = {
            "apiVersion": api,
            "kind": kind,
            "metadata": {
                "name": name,
                "namespace": ns,
                "labels": labels,
            },
            "spec": {},
            "status": {},
        }
        if uid:
            obj["metadata"]["uid"] = uid
        if pipeline:
            obj["spec"]["pipelineRef"] = {"name": pipeline}
        if succeeded or reason:
            obj["status"]["conditions"] = [
                {
                    "type": "Succeeded",
                    "status": succeeded or "Unknown",
                    "reason": reason or None,
                }
            ]
        completion_cell = (row.get("COMPLETIONTIME") or row.get("COMPLETION") or "").strip()
        completion_iso = completion_time_from_kubectl_cell(completion_cell, now=clock)
        if completion_iso:
            obj["status"]["completionTime"] = completion_iso
        start_cell = (row.get("STARTTIME") or row.get("START") or "").strip()
        start_iso = completion_time_from_kubectl_cell(start_cell, now=clock)
        if start_iso:
            obj["status"]["startTime"] = start_iso
        out.append(obj)
    return out
