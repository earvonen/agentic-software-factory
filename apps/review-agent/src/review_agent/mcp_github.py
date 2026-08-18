from __future__ import annotations

import json
import logging
from typing import Any

from llama_stack_client import LlamaStackClient

from review_agent.config import Settings
from review_agent.observability import (
    summarize_responses_response,
    trace_span,
)
from review_agent.connector_tools import (
    ConnectorInfo,
    list_connectors,
    resolve_connector,
)
from review_agent.json_util import parse_json_loose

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


def _response_looks_like_tool_failure(text: str) -> bool:
    t = text.strip().lower()
    if not t:
        return False
    return "missing required parameter" in t or "required parameter:" in t


def _parse_json_list(text: str) -> list[Any]:
    data = parse_json_loose(text)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", "pull_requests", "pullRequests", "data", "files"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


class GitHubMcpClient:
    """GitHub operations exclusively via Llama Stack Responses API + MCP connector."""

    def __init__(self, client: LlamaStackClient, settings: Settings, model_id: str) -> None:
        self._client = client
        self._settings = settings
        self._model_id = model_id

    def _connector(self) -> ConnectorInfo:
        connector = _github_connector(self._client, self._settings)
        if not connector:
            raise RuntimeError(
                f"No GitHub connector; check REVIEW_TOOL_GROUP_IDS="
                f"{self._settings.tool_group_ids!r} and gateway connectors."
            )
        return connector

    def _call_tool(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        prompt: str,
        *,
        trace: bool = True,
    ) -> str:
        connector = self._connector()
        response = _invoke_mcp_tool_via_responses(
            self._client, connector, self._model_id, tool_name, prompt, trace=trace
        )
        text = _first_mcp_output_text(_collect_mcp_call_outputs(response, tool_name))
        if _response_looks_like_tool_failure(text):
            raise RuntimeError(text.strip())
        return text

    def list_open_pulls(self, owner: str, repo: str, base_branch: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        per_page = min(100, max(1, self._settings.mcp_list_pull_requests_per_page))
        tool = self._settings.mcp_tool_list_pull_requests.strip()

        while True:
            kwargs: dict[str, Any] = {
                "owner": owner,
                "repo": repo,
                "state": "open",
                "base": base_branch,
                "page": page,
                "perPage": per_page,
            }
            if self._settings.mcp_list_pull_requests_extra_json:
                extra = json.loads(self._settings.mcp_list_pull_requests_extra_json)
                if isinstance(extra, dict):
                    kwargs.update(extra)

            prompt = (
                f"List open pull requests for {owner}/{repo} targeting base branch {base_branch!r}. "
                f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
            )
            text = self._call_tool(tool, kwargs, prompt, trace=False)
            batch = _parse_json_list(text)
            for item in batch:
                if isinstance(item, dict):
                    out.append(item)

            if len(batch) < per_page:
                break
            page += 1
            if page > 500:
                logger.warning("list_pull_requests pagination stopped at page 500")
                break

        return out

    def get_pull(self, owner: str, repo: str, pull_number: int) -> dict[str, Any]:
        tool = self._settings.mcp_tool_pull_request_read.strip()
        kwargs = {
            "method": "get",
            "owner": owner,
            "repo": repo,
            "pullNumber": pull_number,
        }
        prompt = (
            f"Get pull request #{pull_number} on {owner}/{repo}. "
            f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
        )
        text = self._call_tool(tool, kwargs, prompt)
        parsed = parse_json_loose(text)
        if isinstance(parsed, dict):
            return parsed
        raise RuntimeError(f"Expected JSON object from {tool} get, got: {text[:500]!r}")

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        tool = self._settings.mcp_tool_issue_read.strip()
        kwargs = {
            "method": "get",
            "owner": owner,
            "repo": repo,
            "issue_number": issue_number,
        }
        prompt = (
            f"Get issue #{issue_number} on {owner}/{repo}. "
            f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
        )
        text = self._call_tool(tool, kwargs, prompt)
        parsed = parse_json_loose(text)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Expected JSON object from {tool} get, got: {text[:500]!r}")
        if parsed.get("pull_request") or parsed.get("is_pull_request") or parsed.get("isPullRequest"):
            raise RuntimeError(
                f"#{issue_number} refers to a pull request, not an issue; link a GitHub issue from the PR"
            )
        return parsed

    def list_pull_files(self, owner: str, repo: str, pull_number: int) -> list[dict[str, Any]]:
        tool = self._settings.mcp_tool_pull_request_read.strip()
        out: list[dict[str, Any]] = []
        page = 1
        per_page = 100

        while True:
            kwargs = {
                "method": "get_files",
                "owner": owner,
                "repo": repo,
                "pullNumber": pull_number,
                "page": page,
                "perPage": per_page,
            }
            prompt = (
                f"List files changed in pull request #{pull_number} on {owner}/{repo}. "
                f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
            )
            text = self._call_tool(tool, kwargs, prompt)
            batch = _parse_json_list(text)
            for item in batch:
                if isinstance(item, dict):
                    out.append(item)
            if len(batch) < per_page:
                break
            page += 1
            if page > 200:
                break

        return out

    def merge_pull(
        self,
        owner: str,
        repo: str,
        pull_number: int,
        merge_method: str,
    ) -> dict[str, Any]:
        tool = self._settings.mcp_tool_merge_pull_request.strip()
        kwargs: dict[str, Any] = {
            "owner": owner,
            "repo": repo,
            "pullNumber": pull_number,
            "merge_method": merge_method,
        }
        if self._settings.mcp_merge_pull_request_extra_json:
            extra = json.loads(self._settings.mcp_merge_pull_request_extra_json)
            if isinstance(extra, dict):
                kwargs.update(extra)

        prompt = (
            f"Merge pull request #{pull_number} on {owner}/{repo} using method {merge_method!r}. "
            f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
        )
        text = self._call_tool(tool, kwargs, prompt)
        parsed = parse_json_loose(text)
        if isinstance(parsed, dict):
            return parsed
        if text.strip():
            return {"raw": text.strip()}
        return {}
