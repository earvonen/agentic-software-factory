from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from llama_stack_client import LlamaStackClient

from developer_agent.config import Settings
from developer_agent.observability import (
    summarize_responses_response,
    trace_span,
)
from developer_agent.connector_tools import (
    ConnectorInfo,
    list_connectors,
    resolve_connector,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GitHubIssue:
    number: int
    title: str
    body: str | None
    html_url: str


def _github_connector(client: LlamaStackClient, settings: Settings) -> ConnectorInfo | None:
    connectors = list_connectors(client)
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
    *,
    trace: bool = True,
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
        trace=trace,
    ) as tr:
        response = client.responses.create(
            model=model_id,
            input=prompt,
            tools=[_mcp_tool_for_responses(connector, tool)],
            temperature=0,
        )
        tr.set_outputs(summarize_responses_response(response))
    logger.info("Llama Stack Responses API completed for tool %r", tool)
    return response


def _first_mcp_output_text(outputs: list[str]) -> str:
    for text in outputs:
        if text.strip():
            return text
    return ""


def _issues_from_responses(response: Any, tool_name: str) -> list[GitHubIssue]:
    for text in _collect_mcp_call_outputs(response, tool_name):
        parsed = _parse_json_loose(text)
        issues = _issues_from_mcp_payload(parsed)
        if issues:
            return issues
        if isinstance(parsed, dict) and isinstance(parsed.get("issues"), list):
            return []
    return []


def _looks_like_github_issue_dict(obj: dict[str, Any]) -> bool:
    n = obj.get("number")
    if not isinstance(n, int):
        return False
    return "title" in obj or "html_url" in obj or obj.get("state") in ("open", "closed")


def _deep_find_issue_dicts(obj: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        if _looks_like_github_issue_dict(obj):
            out.append(obj)
            return
        for v in obj.values():
            _deep_find_issue_dicts(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _deep_find_issue_dicts(item, out)


def _parse_json_loose(text: str) -> Any:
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
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def _raw_dicts_to_issues(raw: list[dict[str, Any]]) -> list[GitHubIssue]:
    issues: list[GitHubIssue] = []
    for item in raw:
        if item.get("pull_request"):
            continue
        num = item.get("number")
        if not isinstance(num, int):
            continue
        title = item.get("title") or ""
        body = item.get("body")
        if body is not None and not isinstance(body, str):
            body = str(body)
        html_url = str(item.get("html_url") or "")
        issues.append(GitHubIssue(number=num, title=str(title), body=body, html_url=html_url))
    issues.sort(key=lambda i: i.number)
    return issues


def _issues_from_mcp_payload(parsed: Any) -> list[GitHubIssue]:
    # GraphQL / MCP wrappers: {"issues": [...], "totalCount": N, ...}
    if isinstance(parsed, dict) and isinstance(parsed.get("issues"), list):
        inner = [x for x in parsed["issues"] if isinstance(x, dict)]
        if not inner:
            return []
        return _raw_dicts_to_issues(inner)

    candidates: list[dict[str, Any]] = []
    _deep_find_issue_dicts(parsed, candidates)
    if isinstance(parsed, list):
        for x in parsed:
            if isinstance(x, dict) and _looks_like_github_issue_dict(x):
                candidates.append(x)
    by_num: dict[int, dict[str, Any]] = {}
    for d in candidates:
        n = d.get("number")
        if isinstance(n, int):
            by_num[n] = d
    if not by_num:
        return []
    return _raw_dicts_to_issues(list(by_num.values()))


def list_open_labeled_issues_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    owner: str,
    repo: str,
    label: str,
) -> list[GitHubIssue]:
    lab = label.strip()
    if not lab:
        return []

    kwargs: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "state": "OPEN",
        "labels": [lab],
    }
    if settings.mcp_list_issues_extra_json:
        extra = json.loads(settings.mcp_list_issues_extra_json)
        if not isinstance(extra, dict):
            raise ValueError("DEVELOPER_MCP_LIST_ISSUES_EXTRA_JSON must be a JSON object")
        kwargs.update(extra)

    raw_labels = kwargs.get("labels")
    if isinstance(raw_labels, str):
        kwargs["labels"] = [raw_labels] if raw_labels.strip() else []
    elif raw_labels is None:
        kwargs["labels"] = []
    elif isinstance(raw_labels, list):
        kwargs["labels"] = [str(x) for x in raw_labels if str(x).strip()]

    tool = settings.mcp_list_issues_tool.strip()
    if not tool:
        raise ValueError("DEVELOPER_MCP_LIST_ISSUES_TOOL must be non-empty")

    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError("No GitHub connector is registered with Llama Stack")

    prompt = (
        f"List open GitHub issues for repository {owner}/{repo} with label {lab!r}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    response = _invoke_mcp_tool_via_responses(
        client, connector, model_id, tool, prompt, trace=False
    )

    issues = _issues_from_responses(response, tool)
    if not issues:
        outputs = _collect_mcp_call_outputs(response, tool)
        for text in outputs:
            parsed = _parse_json_loose(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("issues"), list):
                continue
            logger.warning(
                "Responses tool %r returned output but no recognizable issues; excerpt: %s",
                tool,
                text[:500],
            )
            break
    return issues


def get_issue_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    owner: str,
    repo: str,
    issue_number: int,
) -> GitHubIssue:
    """Fetch a single issue by number via GitHub MCP (used in event-handoff mode)."""
    tool = settings.mcp_issue_read_tool.strip()
    if not tool:
        raise ValueError("DEVELOPER_MCP_ISSUE_READ_TOOL must be non-empty")

    kwargs: dict[str, Any] = {
        "method": "get",
        "owner": owner,
        "repo": repo,
        "issue_number": issue_number,
    }
    if settings.mcp_issue_read_extra_json:
        extra = json.loads(settings.mcp_issue_read_extra_json)
        if not isinstance(extra, dict):
            raise ValueError("DEVELOPER_MCP_ISSUE_READ_EXTRA_JSON must be a JSON object")
        kwargs.update(extra)

    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError("No GitHub connector is registered with Llama Stack")

    prompt = (
        f"Get GitHub issue #{issue_number} for repository {owner}/{repo}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    response = _invoke_mcp_tool_via_responses(client, connector, model_id, tool, prompt)
    issues = _issues_from_responses(response, tool)
    for issue in issues:
        if issue.number == issue_number:
            return issue

    text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool))
    parsed = _parse_json_loose(text)
    if isinstance(parsed, dict) and _looks_like_github_issue_dict(parsed):
        if parsed.get("pull_request"):
            raise RuntimeError(f"#{issue_number} refers to a pull request, not an issue")
        num = parsed.get("number")
        if isinstance(num, int) and num == issue_number:
            title = parsed.get("title") or ""
            body = parsed.get("body")
            if body is not None and not isinstance(body, str):
                body = str(body)
            return GitHubIssue(
                number=num,
                title=str(title),
                body=body,
                html_url=str(parsed.get("html_url") or ""),
            )

    raise RuntimeError(
        f"Could not parse issue #{issue_number} from {tool} output: {(text or '')[:500]!r}"
    )


def _extract_pr_url_from_parsed(parsed: Any) -> str | None:
    if isinstance(parsed, dict):
        if "html_url" in parsed and isinstance(parsed["html_url"], str):
            return parsed["html_url"]
        if "url" in parsed and isinstance(parsed["url"], str) and "pull" in parsed["url"]:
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
    tool = settings.mcp_create_pull_request_tool.strip()
    if not tool:
        raise ValueError("DEVELOPER_MCP_CREATE_PULL_REQUEST_TOOL must be non-empty")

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
        if not isinstance(extra, dict):
            raise ValueError("DEVELOPER_MCP_CREATE_PULL_REQUEST_EXTRA_JSON must be a JSON object")
        kwargs.update(extra)

    connector = _github_connector(client, settings)
    if not connector:
        raise RuntimeError("No GitHub connector is registered with Llama Stack")

    prompt = (
        f"Create a pull request on repository {owner}/{repo}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    response = _invoke_mcp_tool_via_responses(client, connector, model_id, tool, prompt)
    text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool))
    parsed = _parse_json_loose(text)
    if parsed is not None:
        url = _extract_pr_url_from_parsed(parsed)
        if url:
            return url
    if text.strip().startswith("http"):
        return text.strip().split()[0]
    return text.strip() or "(MCP returned no PR URL; check tool output)"
