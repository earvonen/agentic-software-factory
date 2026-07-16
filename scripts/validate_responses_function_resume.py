#!/usr/bin/env python3
"""Inspect Responses API behavior when inline function tools need client execution."""
from __future__ import annotations

import json
import httpx
from llama_stack_client import LlamaStackClient

client = LlamaStackClient(base_url="http://llamastack-service:8321", timeout=600.0)
model = "vllm/MiniMax-M2.7"

fn = {
    "type": "function",
    "name": "workspace_echo",
    "description": "Echo text from local workspace (client-side only).",
    "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
}

r1 = client.responses.create(
    model=model,
    input='Call workspace_echo with text "ping" only. Do not use other tools.',
    tools=[fn],
    max_infer_iters=4,
    temperature=0,
)
plain = r1.model_dump(mode="python")
print("R1 status:", plain.get("status"))
print("R1 output types:", [x.get("type") for x in plain.get("output", []) if isinstance(x, dict)])

call_id = None
for item in plain.get("output", []):
    if isinstance(item, dict) and item.get("type") == "function_call":
        call_id = item.get("call_id") or item.get("id")
        print("function_call:", json.dumps(item)[:500])

if not call_id:
    print("No function_call in R1; cannot test resume")
    raise SystemExit(1)

r2 = client.responses.create(
    model=model,
    input=[{"type": "function_call_output", "call_id": call_id, "output": "pong"}],
    previous_response_id=r1.id,
    tools=[fn],
    max_infer_iters=3,
    temperature=0,
)
p2 = r2.model_dump(mode="python")
print("R2 status:", p2.get("status"))
print("R2 output_text:", (r2.output_text or "")[:400])
print("R2 output types:", [x.get("type") for x in p2.get("output", []) if isinstance(x, dict)])
