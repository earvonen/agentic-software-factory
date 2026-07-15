from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable

from llama_stack_client import BadRequestError, LlamaStackClient

from developer_agent.connector_tools import collect_mcp_tools, invoke_tool, list_connectors, uses_legacy_tool_runtime

logger = logging.getLogger(__name__)

LOCAL_TOOL_NAMES = frozenset(
    {
        "workspace_read_file",
        "workspace_write_file",
        "workspace_list_files",
    }
)

# MCP tools that let the model wander to other repos or create new ones.
BLOCKED_MCP_TOOLS = frozenset(
    {
        "search_repositories",
        "create_repository",
        "fork_repository",
        "get_me",
    }
)


def _flatten_mcp_content_to_text(result: Any) -> str:
    """
    Llama Stack often returns tool content as a list of blocks
    (e.g. TextContentItem with a ``text`` field) rather than a bare string.
    """
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = [_flatten_mcp_content_to_text(x) for x in result]
        return "\n".join(p for p in parts if p)
    if isinstance(result, dict):
        if isinstance(result.get("text"), str):
            return result["text"]
        if isinstance(result.get("content"), list):
            return _flatten_mcp_content_to_text(result["content"])
    text_attr = getattr(result, "text", None)
    if isinstance(text_attr, str):
        return text_attr
    if hasattr(result, "model_dump"):
        d = result.model_dump(mode="python")
        if isinstance(d, dict):
            if isinstance(d.get("text"), str):
                return d["text"]
            if isinstance(d.get("content"), list):
                return _flatten_mcp_content_to_text(d["content"])
    return ""


def _tool_result_to_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    flat = _flatten_mcp_content_to_text(result)
    if flat:
        return flat
    if hasattr(result, "model_dump"):
        return json.dumps(result.model_dump(), default=str)
    return str(result)


def tool_invocation_content_as_text(result: Any) -> str:
    """Normalize MCP tool return values to text (shared by the chat loop and direct MCP calls)."""
    return _tool_result_to_text(result)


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


def build_openai_tools_from_defs(tool_defs: list[Any]) -> list[dict[str, Any]]:
    openai_tools: list[dict[str, Any]] = []
    for td in tool_defs:
        name = getattr(td, "name", None) or td.get("name")
        desc = getattr(td, "description", None) or td.get("description") or ""
        schema = getattr(td, "input_schema", None) or td.get("input_schema") or {
            "type": "object",
            "properties": {},
        }
        openai_tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": schema,
                },
            }
        )
    return openai_tools


def local_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "workspace_list_files",
                "description": "List files under the cloned repository workspace (excluding .git).",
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
        },
        {
            "type": "function",
            "function": {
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
        },
        {
            "type": "function",
            "function": {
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
        },
    ]


def collect_mcp_tool_definitions(
    client: LlamaStackClient,
    tool_group_ids: list[str],
) -> tuple[list[Any], dict[str, str]]:
    """Returns tool defs for chat and a map tool_name -> connector/group id for invoke routing."""
    all_defs, name_to_route = collect_mcp_tools(client, tool_group_ids)
    filtered: list[Any] = []
    filtered_route: dict[str, str] = {}
    for td in all_defs:
        name = getattr(td, "name", None) or (td.get("name") if isinstance(td, dict) else None)
        if not name or name in BLOCKED_MCP_TOOLS:
            if name in BLOCKED_MCP_TOOLS:
                logger.info("Excluding MCP tool %r (not allowed for Developer repo scope)", name)
            continue
        filtered.append(td)
        if name in name_to_route:
            filtered_route[name] = name_to_route[name]
    return filtered, filtered_route


def _scope_github_mcp_args(
    tool_name: str,
    args: dict[str, Any],
    owner: str | None,
    repo: str | None,
) -> dict[str, Any]:
    """Force configured owner/repo on GitHub MCP calls so the model cannot target another repository."""
    if not owner or not repo or tool_name in LOCAL_TOOL_NAMES:
        return args
    out = dict(args)
    out["owner"] = owner
    out["repo"] = repo
    return out


def _assistant_to_message_dict(msg: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"role": "assistant"}
    if msg.content is not None:
        if isinstance(msg.content, str):
            out["content"] = msg.content
        else:
            parts = []
            for block in msg.content:
                if getattr(block, "text", None):
                    parts.append(block.text)
            out["content"] = "\n".join(parts) if parts else None
    else:
        out["content"] = None

    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name if tc.function else None,
                    "arguments": tc.function.arguments if tc.function else "{}",
                },
            }
            for tc in msg.tool_calls
        ]
    return out


def run_tool_assisted_fix(
    client: LlamaStackClient,
    model_id: str,
    tool_group_ids: list[str],
    repo_root: Path,
    system_prompt: str,
    user_prompt: str,
    max_iterations: int,
    *,
    github_owner: str | None = None,
    github_repo: str | None = None,
    max_tool_output_chars: int = 30000,
    max_chat_history_chars: int = 350000,
    max_context_retries: int = 1,
) -> str:
    mcp_defs, name_to_route = collect_mcp_tool_definitions(client, tool_group_ids)
    openai_tools = build_openai_tools_from_defs(mcp_defs) + local_tool_definitions()
    connectors = [] if uses_legacy_tool_runtime(client) else list_connectors(client)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    dispatch_local: dict[str, Callable[..., str]] = {
        "workspace_read_file": lambda **kw: _local_workspace_read(repo_root, kw["rel_path"]),
        "workspace_write_file": lambda **kw: _local_workspace_write(
            repo_root, kw["rel_path"], kw["content"]
        ),
        "workspace_list_files": lambda **kw: _local_workspace_list(
            repo_root, int(kw.get("max_entries") or 400)
        ),
    }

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

    def _messages_char_budget(msgs: list[dict[str, Any]]) -> int:
        total = 0
        for m in msgs:
            c = m.get("content")
            if isinstance(c, str):
                total += len(c)
        return total

    def _prune_messages_in_place(msgs: list[dict[str, Any]], target_chars: int) -> int:
        """
        Drop oldest tool results first, then oldest assistant messages,
        while keeping the initial system+user prompts.
        Returns number of messages removed.
        """
        removed = 0
        if len(msgs) <= 2:
            return 0

        def budget() -> int:
            return _messages_char_budget(msgs)

        idx = 2
        while budget() > target_chars and idx < len(msgs):
            if msgs[idx].get("role") == "tool":
                msgs.pop(idx)
                removed += 1
                continue
            idx += 1

        idx = 2
        while budget() > target_chars and idx < len(msgs):
            if msgs[idx].get("role") == "assistant":
                msgs.pop(idx)
                removed += 1
                continue
            idx += 1

        while budget() > target_chars and len(msgs) > 2:
            msgs.pop(2)
            removed += 1
        return removed

    def _is_context_length_error(e: Exception) -> bool:
        s = str(e).lower()
        return "context length" in s or "input tokens" in s or "maximum input length" in s

    last_text = ""
    retries_left = max_context_retries
    i = 0
    while i < max_iterations:
        try:
            resp = client.chat.completions.create(
                model=model_id,
                messages=messages,
                tools=openai_tools,
                tool_choice="auto",
                temperature=0.2,
            )
        except BadRequestError as e:
            if retries_left > 0 and _is_context_length_error(e):
                before = _messages_char_budget(messages)
                removed = _prune_messages_in_place(
                    messages, max(20000, int(max_chat_history_chars * 0.7))
                )
                after = _messages_char_budget(messages)
                logger.warning(
                    "Context limit hit; pruned %s message(s), chars %s -> %s, retrying (%s left)",
                    removed,
                    before,
                    after,
                    retries_left,
                )
                retries_left -= 1
                continue
            raise
        choice = resp.choices[0]
        msg = choice.message
        tcalls = getattr(msg, "tool_calls", None) or []

        if not tcalls:
            c = getattr(msg, "content", None)
            if isinstance(c, str):
                last_text = c
            elif c is None:
                last_text = ""
            else:
                parts = [getattr(b, "text", "") for b in c if getattr(b, "text", None)]
                last_text = "\n".join(parts)
            break

        messages.append(_assistant_to_message_dict(msg))

        for tc in tcalls:
            fn = getattr(tc, "function", None)
            if fn is None:
                continue
            fname = fn.name or ""
            raw_args = fn.arguments or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {}

            if fname in LOCAL_TOOL_NAMES:
                try:
                    fn = dispatch_local[fname]
                    result_text = fn(**args)
                except Exception as e:
                    result_text = f"error: {e}"
            else:
                tg = name_to_route.get(fname)
                if not tg:
                    result_text = f"unknown tool {fname!r} (not in MCP tool groups)"
                else:
                    try:
                        scoped_args = _scope_github_mcp_args(fname, args, github_owner, github_repo)
                        if scoped_args != args:
                            logger.info(
                                "Scoped MCP tool %r to repository %s/%s (model sent %s)",
                                fname,
                                github_owner,
                                github_repo,
                                args,
                            )
                        inv = invoke_tool(
                            client,
                            fname,
                            scoped_args,
                            connector_id=tg,
                            connectors=connectors,
                        )
                        if inv.error_message:
                            result_text = f"error: {inv.error_message}"
                        else:
                            result_text = _tool_result_to_text(inv.content)
                    except Exception as e:
                        result_text = f"invoke error: {e}"

            raw_len = len(result_text or "")
            result_text, truncated = _truncate(result_text, max_tool_output_chars)
            logger.info(
                "Tool call: %s (chars=%s%s)",
                fname,
                raw_len,
                ", truncated" if truncated else "",
            )

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id or "",
                    "content": result_text,
                }
            )

            if _messages_char_budget(messages) > max_chat_history_chars:
                removed = _prune_messages_in_place(messages, max_chat_history_chars)
                if removed:
                    logger.info(
                        "Pruned chat history to stay under budget (removed %s message(s))",
                        removed,
                    )

        logger.debug("LLM iteration %s completed", i + 1)
        i += 1
    else:
        last_text = last_text or "(max iterations reached)"

    return last_text
