"""Parse Kubernetes MCP tool output: kubectl-style tables and YAML/JSON resource docs."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import yaml

from rummager_agent.json_util import parse_json_loose

logger = logging.getLogger(__name__)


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


def resource_list_from_mcp_text(
    text: str,
    *,
    default_namespace: str | None = None,
) -> list[dict[str, Any]]:
    """
    Turn MCP list-tool text into resource-like dicts when possible.

    Prefer a JSON list/dict; otherwise synthesize minimal objects from a kubectl table
    (enough for failure/pipeline filters; hydrate with ``resources_get`` for full specs).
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
        status_col = (row.get("STATUS") or "").strip()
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
        if status_col:
            obj["status"]["phase"] = status_col
        out.append(obj)
    return out
