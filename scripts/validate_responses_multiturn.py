#!/usr/bin/env python3
"""Validate Llama Stack Responses API for multi-turn / multi-iteration MCP loops.

Run inside the cluster (e.g. developer-agent pod) where LLAMA_STACK_BASE_URL resolves.

Tests:
  A) Server-side MCP loop: one responses.create with max_infer_iters > 1
  B) previous_response_id: continue conversation after first MCP response
  C) Mixed MCP + inline function tool (function tools need client execution)
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx
from llama_stack_client import LlamaStackClient


def _plain(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="python")
    return obj


def _walk_mcp_calls(obj: Any, out: list[dict[str, Any]]) -> None:
    if obj is None:
        return
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="python")
    if isinstance(obj, dict):
        if obj.get("type") == "mcp_call":
            out.append(obj)
        for v in obj.values():
            _walk_mcp_calls(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_mcp_calls(item, out)


def _github_connector(client: LlamaStackClient) -> dict[str, str]:
    base = str(client.base_url).rstrip("/")
    with httpx.Client(base_url=base, timeout=60.0) as http:
        resp = http.get("/v1beta/connectors")
        resp.raise_for_status()
        rows = resp.json().get("data", [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("connector_id") or "")
        url = str(row.get("url") or "")
        if cid and url and ("github" in cid.lower() or "github" in url.lower()):
            return {"connector_id": cid, "url": url}
    if rows and isinstance(rows[0], dict):
        return {
            "connector_id": str(rows[0].get("connector_id") or "github"),
            "url": str(rows[0].get("url") or ""),
        }
    raise RuntimeError("No GitHub connector found")


def _mcp_tool(connector: dict[str, str], tool_name: str | None = None) -> dict[str, Any]:
    tool: dict[str, Any] = {
        "type": "mcp",
        "connector_id": connector["connector_id"],
        "server_label": connector["connector_id"],
        "server_url": connector["url"],
        "require_approval": "never",
    }
    if tool_name:
        tool["allowed_tools"] = [tool_name]
    return tool


def _resolve_model(client: LlamaStackClient) -> str:
    configured = (os.environ.get("LLAMA_STACK_MODEL_ID") or "").strip()
    if configured:
        return configured
    models = client.models.list()
    data = getattr(models, "data", models)
    if not data:
        raise RuntimeError("No models from GET /v1/models")
    return data[0].id


def test_a_server_side_mcp_loop(client: LlamaStackClient, model_id: str, connector: dict[str, str]) -> dict[str, Any]:
    """One request; model may call MCP multiple times within max_infer_iters."""
    owner = os.environ.get("VALIDATE_REPO_OWNER", "earvonen")
    repo = os.environ.get("VALIDATE_REPO_REPO", "redhat-screensaver")
    prompt = (
        f"For GitHub repository {owner}/{repo}: "
        f"1) call get_file_contents for path README.md on the default branch, "
        f"2) call search_code with query 'screensaver' limited to that repo. "
        f"Then summarize in two short bullets."
    )
    response = client.responses.create(
        model=model_id,
        input=prompt,
        instructions="You are a validation harness. Use GitHub MCP tools only; be concise.",
        tools=[_mcp_tool(connector)],
        max_infer_iters=8,
        temperature=0,
    )
    calls = []
    _walk_mcp_calls(_plain(response), calls)
    names = [c.get("name") for c in calls]
    return {
        "test": "A_server_side_mcp_loop",
        "response_id": getattr(response, "id", None),
        "mcp_call_count": len(calls),
        "mcp_tool_names": names,
        "output_text_len": len(getattr(response, "output_text", "") or ""),
        "pass": len(calls) >= 2 and bool(getattr(response, "output_text", "") or ""),
    }


def test_b_previous_response_id(client: LlamaStackClient, model_id: str, connector: dict[str, str]) -> dict[str, Any]:
    owner = os.environ.get("VALIDATE_REPO_OWNER", "earvonen")
    repo = os.environ.get("VALIDATE_REPO_REPO", "redhat-screensaver")
    first = client.responses.create(
        model=model_id,
        input=f"Use GitHub MCP get_file_contents on {owner}/{repo} path README.md. Reply with the first heading only.",
        tools=[_mcp_tool(connector, "get_file_contents")],
        max_infer_iters=5,
        temperature=0,
    )
    second = client.responses.create(
        model=model_id,
        input="What file path did you just read? Answer in one sentence.",
        previous_response_id=first.id,
        tools=[_mcp_tool(connector, "get_file_contents")],
        max_infer_iters=3,
        temperature=0,
    )
    err = None
    try:
        text = (second.output_text or "").strip()
    except Exception as e:
        err = str(e)
        text = ""
    return {
        "test": "B_previous_response_id",
        "first_id": first.id,
        "second_id": getattr(second, "id", None),
        "second_output_excerpt": text[:300],
        "pass": err is None and len(text) > 0,
        "error": err,
    }


def test_c_mixed_mcp_and_function(client: LlamaStackClient, model_id: str, connector: dict[str, str]) -> dict[str, Any]:
    """Document whether inline function tools stall for client-side execution."""
    owner = os.environ.get("VALIDATE_REPO_OWNER", "earvonen")
    repo = os.environ.get("VALIDATE_REPO_REPO", "redhat-screensaver")
    fn_tool = {
        "type": "function",
        "name": "workspace_echo",
        "description": "Echo text from local workspace (client-side only).",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    }
    err = None
    status = "unknown"
    try:
        response = client.responses.create(
            model=model_id,
            input=(
                f"First call workspace_echo with text 'hello', "
                f"then call get_file_contents on {owner}/{repo} README.md. One sentence summary."
            ),
            instructions="Call tools as requested.",
            tools=[fn_tool, _mcp_tool(connector)],
            max_infer_iters=6,
            temperature=0,
        )
        plain = _plain(response)
        calls = []
        _walk_mcp_calls(plain, calls)
        output_types = []
        if isinstance(plain, dict):
            for item in plain.get("output", []) or []:
                if isinstance(item, dict):
                    output_types.append(item.get("type"))
        status = "completed"
        return {
            "test": "C_mixed_mcp_and_function",
            "status": status,
            "output_item_types": output_types,
            "mcp_call_count": len(calls),
            "output_text_excerpt": (getattr(response, "output_text", "") or "")[:300],
            "pass": None,
            "note": "Inspect output_item_types for function_call / mcp_approval_request",
        }
    except Exception as e:
        err = str(e)
        return {
            "test": "C_mixed_mcp_and_function",
            "status": "error",
            "pass": False,
            "error": err,
        }


def main() -> int:
    base_url = os.environ.get("LLAMA_STACK_BASE_URL", "http://llamastack-service:8321")
    client = LlamaStackClient(base_url=base_url, timeout=600.0)
    model_id = _resolve_model(client)
    connector = _github_connector(client)
    print(f"model={model_id} connector={connector['connector_id']}", file=sys.stderr)

    results = [
        test_a_server_side_mcp_loop(client, model_id, connector),
        test_b_previous_response_id(client, model_id, connector),
        test_c_mixed_mcp_and_function(client, model_id, connector),
    ]
    print(json.dumps(results, indent=2))

    required = [r for r in results if r.get("pass") is not None]
    ok = all(r.get("pass") for r in required)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
