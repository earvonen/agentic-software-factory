from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable

from llama_stack_client import BadRequestError, LlamaStackClient

from fixer_agent.observability import (
    summarize_responses_request,
    summarize_responses_response,
    trace_span,
)
from fixer_agent.connector_tools import (
    ConnectorInfo,
    list_connector_tools,
    list_connectors,
    resolve_connector,
)

logger = logging.getLogger(__name__)

LOCAL_TOOL_NAMES = frozenset(
    {
        "workspace_read_file",
        "workspace_write_file",
        "workspace_list_files",
    }
)

# GitHub MCP tools that let the model wander outside this fix (other repos, destructive ops).
# create_pull_request / push_files / create_branch / create_or_update_file stay allowed: unlike
# Review, Fixer publishes its own pull request directly from this loop.
BLOCKED_GITHUB_MCP_TOOLS = frozenset(
    {
        "merge_pull_request",
        "fork_repository",
        "create_repository",
        "search_repositories",
        "get_me",
    }
)

# GitHub MCP tools additionally blocked when FIXER_DRY_RUN_NO_PR is set (no publishing at all).
DRY_RUN_EXTRA_BLOCKED_GITHUB_MCP_TOOLS = frozenset(
    {
        "create_pull_request",
        "push_files",
        "create_branch",
        "create_or_update_file",
    }
)

# Kubernetes/OpenShift MCP: read-only cluster context only, never mutation.
_OPENSHIFT_MUTATION_SUBSTRINGS = (
    "delete",
    "create",
    "update",
    "patch",
    "apply",
    "exec",
    "attach",
    "cordon",
    "drain",
    "scale",
    "rollout",
)


def _openshift_tool_blocked(name: str) -> bool:
    n = name.lower()
    return any(s in n for s in _OPENSHIFT_MUTATION_SUBSTRINGS)


def _require_responses_api(client: LlamaStackClient) -> None:
    if not hasattr(client, "responses"):
        raise RuntimeError(
            "Llama Stack client has no responses API; enable 'responses' in gateway config.yaml"
        )


def _resolve_connectors(
    client: LlamaStackClient,
    tool_group_ids: list[str],
) -> tuple[ConnectorInfo | None, ConnectorInfo | None]:
    """Resolve (github_connector, openshift_connector) from FIXER_TOOL_GROUP_IDS."""
    connectors = list_connectors(client)
    github: ConnectorInfo | None = None
    openshift: ConnectorInfo | None = None
    for gid in tool_group_ids:
        connector = resolve_connector(gid, connectors)
        if not connector:
            continue
        low = gid.lower()
        if "openshift" in low or "kubernetes" in low or "k8s" in low:
            openshift = openshift or connector
        else:
            github = github or connector
    return github, openshift


def _mcp_connector_tool(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    *,
    is_blocked: Callable[[str], bool],
    log_reason: str,
) -> dict[str, Any]:
    """Build Responses MCP tool config, excluding blocked tools when discovery succeeds."""
    tool: dict[str, Any] = {
        "type": "mcp",
        "connector_id": connector.connector_id,
        "server_label": connector.connector_id,
        "server_url": connector.url,
        "require_approval": "never",
    }
    try:
        defs = list_connector_tools(client, connector.connector_id)
    except Exception as e:
        logger.warning(
            "Could not list connector tools for %r; allowing all MCP tools: %s",
            connector.connector_id,
            e,
        )
        return tool

    allowed: list[str] = []
    for td in defs:
        if is_blocked(td.name):
            logger.info("Excluding MCP tool %r (%s)", td.name, log_reason)
            continue
        allowed.append(td.name)
    if allowed:
        tool["allowed_tools"] = allowed
    return tool


def _safe_rel_path(repo_root: Path, rel: str) -> Path:
    rel = rel.strip().lstrip("/").replace("\\", "/")
    if ".." in rel.split("/"):
        raise ValueError("invalid path")
    p = (repo_root / rel).resolve()
    root_r = repo_root.resolve()
    try:
        p.relative_to(root_r)
    except ValueError as e:
        raise ValueError("path outside workspace") from e
    return p


def _local_workspace_read(repo_root: Path, rel_path: str) -> str:
    p = _safe_rel_path(repo_root, rel_path)
    if not p.is_file():
        return f"(not a file: {rel_path})"
    return p.read_text(encoding="utf-8", errors="replace")


def _local_workspace_write(repo_root: Path, rel_path: str, content: str) -> str:
    p = _safe_rel_path(repo_root, rel_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"ok: wrote {rel_path} ({len(content)} chars)"


def _local_workspace_list(repo_root: Path, max_entries: int) -> str:
    files: list[str] = []
    for path in sorted(repo_root.rglob("*")):
        if path.is_file():
            try:
                rel = path.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if rel.startswith(".git/"):
                continue
            files.append(rel)
            if len(files) >= max_entries:
                files.append("... truncated ...")
                break
    return "\n".join(files)


def responses_workspace_tool_definitions() -> list[dict[str, Any]]:
    """Inline function tools for Responses API (flat schema, not chat-completions nesting)."""
    return [
        {
            "type": "function",
            "name": "workspace_list_files",
            "description": "List files under the local workspace (excluding dotfiles).",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_entries": {
                        "type": "integer",
                        "description": "Maximum file paths to return",
                        "default": 400,
                    }
                },
            },
        },
        {
            "type": "function",
            "name": "workspace_read_file",
            "description": "Read a UTF-8 text file from the workspace, relative to repo root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string", "description": "Path relative to repository root"},
                },
                "required": ["rel_path"],
            },
        },
        {
            "type": "function",
            "name": "workspace_write_file",
            "description": "Write or overwrite a UTF-8 text file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["rel_path", "content"],
            },
        },
    ]


def _response_plain(response: Any) -> dict[str, Any]:
    if hasattr(response, "model_dump"):
        dumped = response.model_dump(mode="python")
        return dumped if isinstance(dumped, dict) else {}
    return response if isinstance(response, dict) else {}


def _extract_function_calls(plain: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in plain.get("output", []) or []
        if isinstance(item, dict) and item.get("type") == "function_call"
    ]


def _log_mcp_calls(plain: dict[str, Any]) -> None:
    for item in plain.get("output", []) or []:
        if isinstance(item, dict) and item.get("type") == "mcp_call":
            name = item.get("name")
            err = item.get("error")
            if err:
                logger.warning("MCP tool %r failed via gateway: %s", name, err)
            else:
                logger.info("MCP tool (gateway): %r", name)


def _output_text(response: Any) -> str:
    text = getattr(response, "output_text", None)
    if isinstance(text, str) and text.strip():
        return text
    for item in _response_plain(response).get("output", []) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content", []) or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                t = part.get("text")
                if isinstance(t, str) and t.strip():
                    return t
    return ""


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if limit < 1 or not text or len(text) <= limit:
        return text, False
    head = max(1, int(limit * 0.6))
    tail = max(1, limit - head - 200)
    out = (
        text[:head]
        + f"\n\n... [truncated {len(text) - (head + tail)} chars] ...\n\n"
        + text[-tail:]
    )
    return out[:limit], True


def _is_context_length_error(e: Exception) -> bool:
    s = str(e).lower()
    return "context length" in s or "input tokens" in s or "maximum input length" in s


def run_tool_assisted_fix(
    client: LlamaStackClient,
    model_id: str,
    tool_group_ids: list[str],
    repo_root: Path,
    system_prompt: str,
    user_prompt: str,
    max_iterations: int,
    *,
    dry_run: bool = False,
    max_tool_output_chars: int = 30000,
    max_chat_history_chars: int = 350000,
    max_context_retries: int = 1,
) -> str:
    """
    Run Fixer's root-cause-and-repair loop via Llama Stack Responses API.

    Attaches two MCP connectors — GitHub (research + publish the fix PR) and OpenShift/Kubernetes
    (extra cluster context, read-only) — plus local workspace tools. Both MCP tool groups execute
    server-side (max_infer_iters); workspace tools run locally and the loop resumes with
    function_call_output + previous_response_id.
    """
    del max_chat_history_chars  # history stored server-side on Responses chain

    _require_responses_api(client)
    github_connector, openshift_connector = _resolve_connectors(client, tool_group_ids)
    if not github_connector:
        raise RuntimeError(
            f"No GitHub connector for Fixer loop; check FIXER_TOOL_GROUP_IDS "
            f"({tool_group_ids!r}) and gateway connectors."
        )
    if not openshift_connector:
        logger.warning(
            "No OpenShift/Kubernetes connector for Fixer loop; check FIXER_TOOL_GROUP_IDS (%r) "
            "and gateway connectors. Continuing with GitHub MCP + workspace tools only.",
            tool_group_ids,
        )

    blocked_github = set(BLOCKED_GITHUB_MCP_TOOLS)
    if dry_run:
        blocked_github |= DRY_RUN_EXTRA_BLOCKED_GITHUB_MCP_TOOLS
        logger.info("FIXER_DRY_RUN_NO_PR: publishing MCP tools excluded from this loop")

    tools: list[dict[str, Any]] = [
        _mcp_connector_tool(
            client,
            github_connector,
            is_blocked=lambda n: n in blocked_github,
            log_reason="destructive, out-of-scope, or dry-run for Fixer",
        )
    ]
    if openshift_connector:
        tools.append(
            _mcp_connector_tool(
                client,
                openshift_connector,
                is_blocked=_openshift_tool_blocked,
                log_reason="mutating cluster call blocked for Fixer",
            )
        )
    tools += responses_workspace_tool_definitions()

    dispatch_local: dict[str, Callable[..., str]] = {
        "workspace_read_file": lambda **kw: _local_workspace_read(repo_root, kw["rel_path"]),
        "workspace_write_file": lambda **kw: _local_workspace_write(
            repo_root, kw["rel_path"], kw["content"]
        ),
        "workspace_list_files": lambda **kw: _local_workspace_list(
            repo_root, int(kw.get("max_entries") or 400)
        ),
    }

    def _create_response(
        *,
        input_payload: str | list[dict[str, Any]],
        previous_response_id: str | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": model_id,
            "input": input_payload,
            "tools": tools,
            "max_infer_iters": max_iterations,
            "temperature": 0.2,
        }
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        else:
            kwargs["instructions"] = system_prompt
        with trace_span(
            "llama_stack.responses.create",
            span_type="CHAT_MODEL",
            inputs=summarize_responses_request(
                model=model_id,
                input_payload=input_payload,
                instructions=system_prompt if not previous_response_id else None,
                previous_response_id=previous_response_id,
                tools_count=len(tools),
                turn=client_turns,
            ),
            model=model_id,
        ) as trace:
            response = client.responses.create(**kwargs)
            trace.set_outputs(summarize_responses_response(response))
            return response

    retries_left = max_context_retries
    client_turns = 0

    def _start_turn() -> Any:
        nonlocal retries_left
        while True:
            try:
                return _create_response(input_payload=user_prompt)
            except BadRequestError as e:
                if retries_left > 0 and _is_context_length_error(e):
                    logger.warning(
                        "Context limit hit on initial Responses request; retrying (%s left)",
                        retries_left,
                    )
                    retries_left -= 1
                    continue
                raise

    response = _start_turn()

    while client_turns < max_iterations:
        plain = _response_plain(response)
        _log_mcp_calls(plain)

        fcalls = _extract_function_calls(plain)
        if fcalls:
            outputs: list[dict[str, Any]] = []
            for fc in fcalls:
                name = str(fc.get("name") or "")
                call_id = str(fc.get("call_id") or fc.get("id") or "")
                raw_args = fc.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    args = {}
                if name in LOCAL_TOOL_NAMES:
                    with trace_span(
                        "workspace.tool",
                        span_type="TOOL",
                        inputs={"name": name, "arguments": args},
                    ) as tool_trace:
                        try:
                            result_text = dispatch_local[name](**args)
                        except Exception as e:
                            result_text = f"error: {e}"
                        tool_trace.set_outputs({"output": result_text})
                else:
                    result_text = f"error: unknown local tool {name!r}"
                raw_len = len(result_text or "")
                result_text, truncated = _truncate(result_text, max_tool_output_chars)
                logger.info(
                    "Workspace tool: %s (chars=%s%s)",
                    name,
                    raw_len,
                    ", truncated" if truncated else "",
                )
                outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": result_text,
                    }
                )

            client_turns += 1
            response = _create_response(
                input_payload=outputs,
                previous_response_id=response.id,
            )
            continue

        text = _output_text(response)
        if text.strip():
            return text

        status = plain.get("status")
        if status == "completed":
            return text or "(empty model response)"
        logger.warning(
            "Responses turn completed without text or function_call (status=%s); stopping",
            status,
        )
        return text or "(empty model response)"

    return _output_text(response) or "(max iterations reached)"
