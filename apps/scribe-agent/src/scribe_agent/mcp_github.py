from __future__ import annotations

import json
import logging
import re
from typing import Any

from llama_stack_client import LlamaStackClient

from scribe_agent.config import Settings
from scribe_agent.connector_tools import (
    invoke_tool,
    list_connectors,
    resolve_connector,
)
from scribe_agent.llama_tools import tool_invocation_content_as_text

logger = logging.getLogger(__name__)


def _github_connector_id(client: LlamaStackClient, settings: Settings) -> str | None:
    connectors = list_connectors(client)
    for gid in settings.tool_group_id_list:
        connector = resolve_connector(gid, connectors)
        if connector:
            return connector.connector_id
    return None


def invoke_mcp_tool(
    client: LlamaStackClient,
    tool_name: str,
    kwargs: dict[str, Any],
    *,
    connector_id: str | None = None,
) -> str:
    inv = invoke_tool(client, tool_name, kwargs, connector_id=connector_id)
    if inv.error_message:
        raise RuntimeError(f"MCP tool {tool_name!r} failed: {inv.error_message}")
    return tool_invocation_content_as_text(inv.content)


def parse_json_loose(text: str) -> Any:
    text = text.strip()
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
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def _ensure_issue_write_method(kwargs: dict[str, Any], tool: str, method_setting: str | None) -> None:
    if "method" in kwargs and kwargs["method"] is not None and str(kwargs["method"]).strip():
        return
    explicit = (method_setting or "").strip()
    if explicit:
        kwargs["method"] = explicit
    elif tool.strip() == "issue_write":
        kwargs["method"] = "create"


def _response_looks_like_tool_failure(text: str) -> bool:
    t = text.strip().lower()
    if not t:
        return False
    return "missing required parameter" in t or "required parameter:" in t


def _extract_issue_url_from_parsed(parsed: Any) -> str | None:
    if isinstance(parsed, dict):
        if "html_url" in parsed and isinstance(parsed["html_url"], str):
            return parsed["html_url"]
        for k in ("issue", "data", "result"):
            if k in parsed:
                u = _extract_issue_url_from_parsed(parsed[k])
                if u:
                    return u
    return None


def create_issue_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    owner: str,
    repo: str,
    title: str,
    body: str,
    labels: list[str],
) -> str:
    tool = settings.mcp_create_issue_tool.strip()
    if not tool:
        raise ValueError("SCRIBE_MCP_CREATE_ISSUE_TOOL must be non-empty")

    kwargs: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "title": title,
        "body": body,
    }
    lab = [x.strip() for x in labels if x.strip()]
    if lab:
        kwargs["labels"] = lab

    if settings.mcp_create_issue_extra_json:
        extra = json.loads(settings.mcp_create_issue_extra_json)
        if not isinstance(extra, dict):
            raise ValueError("SCRIBE_MCP_CREATE_ISSUE_EXTRA_JSON must be a JSON object")
        kwargs.update(extra)

    raw_labels = kwargs.get("labels")
    if isinstance(raw_labels, str):
        kwargs["labels"] = [raw_labels] if raw_labels.strip() else []
    elif raw_labels is None:
        kwargs.pop("labels", None)
    elif isinstance(raw_labels, list):
        kwargs["labels"] = [str(x) for x in raw_labels if str(x).strip()]

    _ensure_issue_write_method(kwargs, tool, settings.mcp_create_issue_method)

    connector_id = settings.mcp_invoke_tool_group_id
    if connector_id:
        connector_id = connector_id.strip()
    else:
        connector_id = _github_connector_id(client, settings)
    if not connector_id:
        raise RuntimeError(
            f"No GitHub connector for MCP tool {tool!r}; check SCRIBE_TOOL_GROUP_IDS "
            f"({settings.tool_group_ids!r}) and gateway connectors."
        )

    text = invoke_mcp_tool(client, tool, kwargs, connector_id=connector_id)
    if _response_looks_like_tool_failure(text):
        raise RuntimeError(text.strip())
    parsed = parse_json_loose(text)
    if parsed is not None:
        url = _extract_issue_url_from_parsed(parsed)
        if url:
            return url
    if text.strip().startswith("http"):
        return text.strip().split()[0]
    return text.strip() or "(MCP returned no issue URL; check tool output)"
