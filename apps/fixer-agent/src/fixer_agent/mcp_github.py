from __future__ import annotations

import json
import logging
from typing import Any

from llama_stack_client import LlamaStackClient

from fixer_agent.config import Settings
from fixer_agent.observability import (
    summarize_responses_response,
    trace_span,
)
from fixer_agent.connector_tools import ConnectorInfo, list_connectors, resolve_connector
from fixer_agent.json_util import parse_json_loose

logger = logging.getLogger(__name__)


def _github_connector(client: LlamaStackClient, settings: Settings) -> ConnectorInfo | None:
    connectors = list_connectors(client)
    override = (settings.mcp_invoke_tool_group_id or "").strip()
    if override:
        hit = resolve_connector(override, connectors)
        if hit:
            return hit
        by_id = {c.connector_id: c for c in connectors}
        if override in by_id:
            return by_id[override]
    for gid in settings.tool_group_id_list:
        if "openshift" in gid.lower() or "kubernetes" in gid.lower():
            continue
        connector = resolve_connector(gid, connectors)
        if connector:
            return connector
    return None


def _mcp_tool_for_responses(connector: ConnectorInfo, tool_name: str) -> dict[str, Any]:
    return {
        "type": "mcp",
        "connector_id": connector.connector_id,
        "server_label": connector.connector_id,
        "server_url": connector.url,
        "require_approval": "never",
        "allowed_tools": [tool_name],
    }


def _response_to_plain(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="python")
    return obj


def _collect_mcp_call_outputs(response: Any, tool_name: str) -> list[str]:
    texts: list[str] = []

    def walk(obj: Any) -> None:
        if obj is None:
            return
        if hasattr(obj, "model_dump"):
            obj = obj.model_dump(mode="python")
        if isinstance(obj, dict):
            if obj.get("type") == "mcp_call" and obj.get("name") == tool_name:
                err = obj.get("error")
                if err:
                    raise RuntimeError(f"MCP tool {tool_name!r} failed via Llama Stack: {err}")
                out = obj.get("output")
                if isinstance(out, str) and out.strip():
                    texts.append(out)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(getattr(response, "output", None))
    walk(_response_to_plain(response))

    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        texts.append(output_text)
    return texts


def _require_responses_api(client: LlamaStackClient) -> None:
    if not hasattr(client, "responses"):
        raise RuntimeError(
            "Llama Stack client has no responses API; enable 'responses' in gateway config.yaml"
        )


def _invoke_mcp_tool_via_responses(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    tool: str,
    prompt: str,
) -> Any:
    _require_responses_api(client)
    with trace_span(
        "llama_stack.mcp.invoke",
        span_type="TOOL",
        inputs={
            "tool": tool,
            "connector_id": connector.connector_id,
            "prompt": prompt,
        },
        tool=tool,
        connector_id=connector.connector_id,
    ) as trace:
        response = client.responses.create(
            model=model_id,
            input=prompt,
            tools=[_mcp_tool_for_responses(connector, tool)],
            temperature=0,
        )
        trace.set_outputs(summarize_responses_response(response))
    logger.info("Llama Stack Responses API completed for tool %r", tool)
    return response


def _first_mcp_output_text(outputs: list[str]) -> str:
    for text in outputs:
        if text.strip():
            return text
    return ""


def _extract_pr_url_from_parsed(parsed: Any) -> str | None:
    if isinstance(parsed, dict):
        if isinstance(parsed.get("html_url"), str):
            return parsed["html_url"]
        if isinstance(parsed.get("url"), str) and "pull" in parsed["url"]:
            return parsed["url"]
        for k in ("pull_request", "data", "result"):
            if k in parsed:
                u = _extract_pr_url_from_parsed(parsed[k])
                if u:
                    return u
    return None


def create_pull_request_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    owner: str,
    repo: str,
    title: str,
    body: str,
    head: str,
    base: str,
) -> str:
    """
    Post-loop fallback: open the pull request via GitHub MCP if the model's own in-loop
    ``create_pull_request`` call did not surface a PR URL in its summary text.
    """
    tool = settings.mcp_tool_create_pull_request.strip()
    if not tool:
        raise ValueError("FIXER_MCP_TOOL_CREATE_PULL_REQUEST must be non-empty")

    kwargs: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "title": title,
        "body": body,
        "head": head,
        "base": base,
    }
    if settings.mcp_create_pull_request_extra_json:
        extra = json.loads(settings.mcp_create_pull_request_extra_json)
        if isinstance(extra, dict):
            kwargs.update(extra)

    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No GitHub connector; check FIXER_TOOL_GROUP_IDS={settings.tool_group_ids!r} and "
            "gateway connectors."
        )

    prompt = (
        f"Create a pull request on repository {owner}/{repo}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    response = _invoke_mcp_tool_via_responses(client, connector, model_id, tool, prompt)
    text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool))
    parsed = parse_json_loose(text)
    if parsed is not None:
        url = _extract_pr_url_from_parsed(parsed)
        if url:
            return url
    if text.strip().startswith("http"):
        return text.strip().split()[0]
    return text.strip() or "(MCP returned no PR URL; check tool output)"
