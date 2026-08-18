from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_initialized = False
_agent_name: str | None = None
_TRACE_MAX_CHARS = max(512, int(os.environ.get("MLFLOW_TRACE_MAX_CHARS", "12000")))


def mlflow_enabled() -> bool:
    return os.environ.get("FACTORY_MLFLOW_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _truncate_trace_text(text: str, limit: int | None = None) -> str:
    limit = limit or _TRACE_MAX_CHARS
    if not text or len(text) <= limit:
        return text
    head = max(1, int(limit * 0.65))
    tail = max(1, limit - head - 80)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n…[{omitted} chars truncated]…\n\n{text[-tail:]}"


def _sanitize_for_trace(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        return "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate_trace_text(value)
    if isinstance(value, bytes):
        return _truncate_trace_text(value.decode("utf-8", errors="replace"))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 40:
                out["…"] = f"({len(value) - 40} more keys)"
                break
            out[str(k)] = _sanitize_for_trace(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [_sanitize_for_trace(v, depth=depth + 1) for v in value[:25]]
        if len(value) > 25:
            items.append(f"…({len(value) - 25} more items)")
        return items
    return _truncate_trace_text(str(value))


def _response_plain(response: Any) -> dict[str, Any]:
    if hasattr(response, "model_dump"):
        dumped = response.model_dump(mode="python")
        return dumped if isinstance(dumped, dict) else {}
    return response if isinstance(response, dict) else {}


def _output_text_from_plain(plain: dict[str, Any]) -> str:
    for item in plain.get("output", []) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content", []) or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                t = part.get("text")
                if isinstance(t, str) and t.strip():
                    return t
    return ""


def summarize_responses_request(
    *,
    model: str,
    input_payload: str | list[dict[str, Any]],
    instructions: str | None = None,
    previous_response_id: str | None = None,
    tools_count: int | None = None,
    turn: int | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {"model": model}
    if turn is not None:
        summary["turn"] = turn
    if previous_response_id:
        summary["previous_response_id"] = previous_response_id
    if tools_count is not None:
        summary["tools_count"] = tools_count
    if instructions:
        summary["instructions"] = _truncate_trace_text(instructions)
    if isinstance(input_payload, str):
        summary["input"] = _truncate_trace_text(input_payload)
    else:
        items: list[dict[str, Any]] = []
        for entry in input_payload:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "function_call_output":
                items.append(
                    {
                        "type": entry.get("type"),
                        "call_id": entry.get("call_id"),
                        "output": _truncate_trace_text(str(entry.get("output") or "")),
                    }
                )
            else:
                items.append(_sanitize_for_trace(entry))
        summary["input"] = {"items": items, "count": len(input_payload)}
    return summary


def summarize_responses_response(response: Any) -> dict[str, Any]:
    plain = _response_plain(response)
    text = getattr(response, "output_text", None)
    if not isinstance(text, str) or not text.strip():
        text = _output_text_from_plain(plain)

    mcp_calls: list[dict[str, Any]] = []
    function_calls: list[dict[str, Any]] = []
    for item in plain.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "mcp_call":
            mcp_calls.append(
                {
                    "name": item.get("name"),
                    "server_label": item.get("server_label"),
                    "arguments": _sanitize_for_trace(item.get("arguments")),
                    "output": _sanitize_for_trace(item.get("output")),
                    "error": item.get("error"),
                }
            )
        elif kind == "function_call":
            function_calls.append(
                {
                    "name": item.get("name"),
                    "call_id": item.get("call_id") or item.get("id"),
                    "arguments": _sanitize_for_trace(item.get("arguments")),
                }
            )

    out: dict[str, Any] = {
        "id": plain.get("id"),
        "status": plain.get("status"),
        "output_text": _truncate_trace_text(text or ""),
        "mcp_calls": mcp_calls,
        "function_calls": function_calls,
    }
    usage = plain.get("usage")
    if usage:
        out["usage"] = _sanitize_for_trace(usage)
    return out


def _preview_text(agent_name: str, span_name: str, payload: Any) -> str:
    parts = [f"agent={agent_name}", f"span={span_name}"]
    if payload is None:
        return " ".join(parts)
    if isinstance(payload, dict):
        for key, value in list(payload.items())[:8]:
            if value is None:
                continue
            text = str(value).replace("\n", " ").strip()
            if len(text) > 160:
                text = text[:160] + "…"
            parts.append(f"{key}={text}")
    else:
        text = str(payload).replace("\n", " ").strip()
        if len(text) > 400:
            text = text[:400] + "…"
        parts.append(text)
    return _truncate_trace_text(" ".join(parts), limit=500)


def _annotate_trace_root(agent_name: str, span_name: str, inputs: Any = None) -> None:
    try:
        import mlflow

        mlflow.update_current_trace(
            tags={"factory.agent": agent_name},
            request_preview=_preview_text(agent_name, span_name, inputs),
        )
    except Exception:
        logger.debug("Failed to annotate MLflow trace root", exc_info=True)


def _annotate_trace_response(agent_name: str, span_name: str, outputs: Any) -> None:
    try:
        import mlflow

        mlflow.update_current_trace(
            response_preview=_preview_text(agent_name, span_name, outputs),
        )
    except Exception:
        logger.debug("Failed to annotate MLflow trace response preview", exc_info=True)


def init_mlflow(agent_name: str) -> None:
    """Configure MLflow tracing from factory-agent-config env vars. No-op when disabled."""
    global _initialized, _agent_name
    _agent_name = agent_name
    if not mlflow_enabled():
        return
    if _initialized:
        return

    tracking_uri = (os.environ.get("MLFLOW_TRACKING_URI") or "").strip()
    if not tracking_uri:
        logger.warning(
            "FACTORY_MLFLOW_ENABLED=true but MLFLOW_TRACKING_URI is unset; MLflow tracing disabled"
        )
        return

    try:
        import mlflow
    except ImportError:
        logger.warning("mlflow package not installed; tracing disabled")
        return

    try:
        auth = (os.environ.get("MLFLOW_TRACKING_AUTH") or "kubernetes-namespaced").strip()
        if auth:
            os.environ["MLFLOW_TRACKING_AUTH"] = auth

        workspace = (os.environ.get("MLFLOW_WORKSPACE") or "").strip()
        if workspace:
            os.environ["MLFLOW_WORKSPACE"] = workspace
            if hasattr(mlflow, "set_workspace"):
                mlflow.set_workspace(workspace)

        if os.environ.get("MLFLOW_TRACKING_INSECURE_TLS", "").strip().lower() in (
            "1",
            "true",
            "yes",
        ):
            os.environ["MLFLOW_TRACKING_INSECURE_TLS"] = "true"
            try:
                import urllib3

                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:
                pass

        mlflow.set_tracking_uri(tracking_uri)
        experiment = (
            os.environ.get("MLFLOW_EXPERIMENT_NAME") or "agentic-software-factory"
        ).strip()
        try:
            mlflow.set_experiment(experiment)
        except Exception:
            try:
                mlflow.create_experiment(experiment)
            except Exception:
                pass
            mlflow.set_experiment(experiment)

        _initialized = True
        logger.info(
            "MLflow tracing enabled for %s (uri=%s experiment=%s workspace=%s)",
            agent_name,
            tracking_uri,
            experiment,
            workspace or "(default)",
        )
    except Exception:
        logger.exception(
            "MLflow init failed for %s; continuing without tracing", agent_name
        )


@dataclass
class TraceRecorder:
    _span: Any
    _is_trace_root: bool = False
    _agent_name: str | None = None
    _span_name: str = ""

    def set_outputs(self, outputs: Any) -> None:
        if self._span is None:
            return
        setter = getattr(self._span, "set_outputs", None)
        if callable(setter):
            try:
                setter(_sanitize_for_trace(outputs))
            except Exception:
                logger.debug("Failed to set MLflow span outputs", exc_info=True)
        if self._is_trace_root and self._agent_name:
            _annotate_trace_response(self._agent_name, self._span_name, outputs)

    def set_attribute(self, key: str, value: Any) -> None:
        if self._span is None:
            return
        setter = getattr(self._span, "set_attribute", None)
        if callable(setter):
            try:
                setter(key, value)
            except Exception:
                pass


@contextmanager
def trace_span(
    name: str,
    *,
    span_type: str = "UNKNOWN",
    inputs: Any = None,
    attributes: dict[str, Any] | None = None,
    trace: bool = True,
    **extra_attributes: Any,
) -> Iterator[TraceRecorder]:
    if not trace or not mlflow_enabled() or not _initialized:
        yield TraceRecorder(None)
        return
    try:
        import mlflow

        merged = dict(attributes or {})
        merged.update({k: v for k, v in extra_attributes.items() if v is not None})
        if _agent_name:
            merged.setdefault("factory.agent", _agent_name)
        with mlflow.start_span(
            name=name,
            span_type=span_type,
            attributes=merged or None,
        ) as span:
            is_root = getattr(span, "parent_id", None) is None
            if inputs is not None:
                setter = getattr(span, "set_inputs", None)
                if callable(setter):
                    try:
                        setter(_sanitize_for_trace(inputs))
                    except Exception:
                        logger.debug("Failed to set MLflow span inputs", exc_info=True)
            if is_root and _agent_name:
                _annotate_trace_root(_agent_name, name, inputs)
            yield TraceRecorder(
                span,
                _is_trace_root=is_root,
                _agent_name=_agent_name,
                _span_name=name,
            )
    except Exception:
        logger.exception("MLflow span %r failed; continuing without trace", name)
        yield TraceRecorder(None)
