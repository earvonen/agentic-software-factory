from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

from llama_stack_client import LlamaStackClient

from scribe_agent.config import Settings
from scribe_agent.observability import (
    summarize_responses_response,
    trace_span,
)
from scribe_agent.connector_tools import (
    ConnectorInfo,
    list_connectors,
    resolve_connector,
)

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
        connector = resolve_connector(gid, connectors)
        if connector:
            return connector
    return None


def _mcp_tool_for_responses(
    connector: ConnectorInfo,
    tool_name: str,
) -> dict[str, Any]:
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


def _extract_issue_number_from_parsed(parsed: Any) -> int | None:
    if isinstance(parsed, dict):
        n = parsed.get("number")
        if isinstance(n, int) and n >= 1:
            return n
        for k in ("issue", "data", "result"):
            if k in parsed:
                found = _extract_issue_number_from_parsed(parsed[k])
                if found is not None:
                    return found
    return None


def _extract_issue_number_from_url(url: str) -> int | None:
    m = re.search(r"/issues/(\d+)", url, re.I)
    if not m:
        return None
    return int(m.group(1))


def _file_text_from_mcp_payload(text: str) -> str:
    """Best-effort decode of GitHub MCP get_file_contents output to UTF-8 source text."""
    stripped = text.strip()
    # Gateway without resource-flatten only forwards the download status line.
    if stripped.lower().startswith("successfully downloaded") and "\n" not in stripped:
        raise RuntimeError(
            "get_file_contents returned download status without file body "
            "(MCP EmbeddedResource not forwarded). Ensure github-mcp flatten proxy is deployed."
        )
    parsed = parse_json_loose(text)
    if isinstance(parsed, dict):
        content = parsed.get("content")
        encoding = str(parsed.get("encoding") or "").lower()
        if isinstance(content, str) and content.strip():
            if encoding == "base64":
                try:
                    raw = base64.b64decode(content.replace("\n", ""))
                    return raw.decode("utf-8", errors="replace")
                except Exception:
                    logger.warning("Failed to base64-decode get_file_contents payload; using raw content")
            return content
        for key in ("text", "data", "file"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, dict):
                nested = val.get("content") or val.get("text")
                if isinstance(nested, str) and nested.strip():
                    return nested
    return text


def get_file_contents_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    owner: str,
    repo: str,
    path: str,
    ref: str,
) -> str:
    """Fetch a file from owner/repo at ref via Responses API + get_file_contents."""
    tool = settings.mcp_get_file_contents_tool.strip() or "get_file_contents"
    kwargs: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "path": path,
        "ref": ref,
    }
    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No GitHub connector for MCP tool {tool!r}; check SCRIBE_TOOL_GROUP_IDS "
            f"({settings.tool_group_ids!r}) and gateway connectors."
        )
    prompt = (
        f"Read the file at path {path!r} from repository {owner}/{repo} on ref {ref!r}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}. "
        "Return the file contents."
    )
    response = _invoke_mcp_tool_via_responses(client, connector, model_id, tool, prompt)
    text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool))
    if _response_looks_like_tool_failure(text):
        raise RuntimeError(text.strip())
    if not text.strip():
        raise RuntimeError(f"{tool!r} returned empty output for {owner}/{repo}:{path}@{ref}")
    return _file_text_from_mcp_payload(text)


def create_issue_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    owner: str,
    repo: str,
    title: str,
    body: str,
    labels: list[str],
) -> tuple[str, int | None]:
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

    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No GitHub connector for MCP tool {tool!r}; check SCRIBE_TOOL_GROUP_IDS "
            f"({settings.tool_group_ids!r}) and gateway connectors."
        )

    prompt = (
        f"Create a GitHub issue on repository {owner}/{repo}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    response = _invoke_mcp_tool_via_responses(client, connector, model_id, tool, prompt)
    text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool))
    if _response_looks_like_tool_failure(text):
        raise RuntimeError(text.strip())
    parsed = parse_json_loose(text)
    url: str | None = None
    number: int | None = None
    if parsed is not None:
        url = _extract_issue_url_from_parsed(parsed)
        number = _extract_issue_number_from_parsed(parsed)
    if not url and text.strip().startswith("http"):
        url = text.strip().split()[0]
    if not url:
        url = text.strip() or "(MCP returned no issue URL; check tool output)"
    if number is None:
        number = _extract_issue_number_from_url(url)
    return url, number
