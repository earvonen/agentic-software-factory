from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from llama_stack_client import LlamaStackClient

from rummager_agent.config import Settings
from rummager_agent.connector_tools import ConnectorInfo, list_connectors, resolve_connector
from rummager_agent.k8s_text import parse_resource_document, resource_list_from_mcp_text
from rummager_agent.observability import summarize_responses_response, trace_span

logger = logging.getLogger(__name__)


@dataclass
class PodRef:
    namespace: str
    name: str
    uid: str
    phase: str
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class PodLogSnapshot:
    """Logs from one pod (optionally multiple containers)."""

    namespace: str
    pod_name: str
    pod_uid: str
    phase: str
    container_logs: list[str] = field(default_factory=list)

    @property
    def combined_log(self) -> str:
        return "\n\n".join(self.container_logs) if self.container_logs else ""


def _openshift_connector(client: LlamaStackClient, settings: Settings) -> ConnectorInfo | None:
    connectors = list_connectors(client)
    for gid in settings.tool_group_id_list:
        if "github" in gid.lower():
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


def _call_tool(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    tool_name: str,
    kwargs: dict[str, Any],
    prompt: str,
    *,
    trace: bool = True,
) -> str:
    _require_responses_api(client)
    with trace_span(
        "llama_stack.mcp.invoke",
        span_type="TOOL",
        inputs={
            "tool": tool_name,
            "connector_id": connector.connector_id,
            "prompt": prompt,
        },
        tool=tool_name,
        connector_id=connector.connector_id,
        trace=trace,
    ) as trace_rec:
        response = client.responses.create(
            model=model_id,
            input=prompt,
            tools=[_mcp_tool_for_responses(connector, tool_name)],
            temperature=0,
        )
        trace_rec.set_outputs(summarize_responses_response(response))
    logger.info("Llama Stack Responses API completed for tool %r", tool_name)
    for text in _collect_mcp_call_outputs(response, tool_name):
        if text.strip():
            return text
    return ""


def _parse_resource_object(text: str) -> dict[str, Any] | None:
    data = parse_resource_document(text)
    if isinstance(data, dict):
        for k in ("resource", "object", "result", "data"):
            v = data.get(k)
            if isinstance(v, dict) and ("metadata" in v or "kind" in v):
                return v
        return data
    return None


def _pod_ref_from_item(item: dict[str, Any], default_namespace: str) -> PodRef | None:
    md = item.get("metadata") or {}
    name = str(md.get("name") or "").strip()
    if not name:
        return None
    ns = str(md.get("namespace") or default_namespace).strip()
    uid = str(md.get("uid") or name).strip()
    labels = md.get("labels") or {}
    if not isinstance(labels, dict):
        labels = {}
    status = item.get("status") or {}
    phase = str(status.get("phase") or "?")
    # Table synthesis may leave phase empty; STATUS column may live as a sibling key after parse.
    if phase == "?" and item.get("STATUS"):
        phase = str(item.get("STATUS"))
    return PodRef(namespace=ns, name=name, uid=uid, phase=phase, labels={str(k): str(v) for k, v in labels.items()})


def _container_names_from_pod(pod: dict[str, Any]) -> list[str]:
    spec = pod.get("spec") or {}
    names: list[str] = []
    for key in ("containers", "initContainers"):
        for c in spec.get(key) or []:
            if isinstance(c, dict) and c.get("name"):
                names.append(str(c["name"]))
    return names


def list_pods_matching_label(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
) -> list[PodRef]:
    """List Pods matching the configured label via Kubernetes MCP (table or JSON)."""
    connector = _openshift_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No OpenShift/Kubernetes connector for Rummager poll; check RUMMAGER_TOOL_GROUP_IDS="
            f"{settings.tool_group_ids!r} and gateway connectors."
        )

    selector = f"{settings.pod_label_name.strip()}={settings.pod_label_value.strip()}"
    ns = settings.kubernetes_namespace

    # Prefer dedicated pods_list_in_namespace when available; fall back to resources_list.
    tool = settings.mcp_tool_pods_list_in_namespace.strip()
    kwargs: dict[str, Any] = {"namespace": ns, "labelSelector": selector}
    prompt = (
        f"List Pods in namespace {ns!r} with labelSelector {selector!r}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    try:
        text = _call_tool(client, connector, model_id, tool, kwargs, prompt, trace=False)
    except RuntimeError as e:
        logger.warning("%s failed (%s); falling back to resources_list", tool, e)
        text = ""

    items = resource_list_from_mcp_text(text, default_namespace=ns) if text else []
    if not items:
        tool = settings.mcp_tool_resources_list.strip()
        kwargs = {
            "apiVersion": "v1",
            "kind": "Pod",
            "namespace": ns,
            "labelSelector": selector,
        }
        prompt = (
            f"List Pod resources (apiVersion v1) in namespace {ns!r} with labelSelector {selector!r}. "
            f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
        )
        text = _call_tool(client, connector, model_id, tool, kwargs, prompt, trace=False)
        items = resource_list_from_mcp_text(text, default_namespace=ns)

    logger.info(
        "Pod list: parsed %s item(s) for selector %s in %s (MCP output len=%s)",
        len(items),
        selector,
        ns,
        len(text or ""),
    )

    refs: list[PodRef] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        # Enforce label match when labels were parsed; otherwise trust MCP labelSelector.
        labels = (item.get("metadata") or {}).get("labels") or {}
        if isinstance(labels, dict) and labels:
            if str(labels.get(settings.pod_label_name, "")) != settings.pod_label_value:
                continue
            # Skip Tekton Task pods that often share the app label with the Deployment.
            if any(str(k).startswith("tekton.dev/") for k in labels):
                continue
        ref = _pod_ref_from_item(item, ns)
        if not ref:
            continue
        # Prefer live app pods; ignore Completed/Succeeded build leftovers.
        if ref.phase and ref.phase not in ("Running", "Pending", "Unknown", "?"):
            continue
        refs.append(ref)
    return refs


def _resources_get_pod(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    namespace: str,
    name: str,
) -> dict[str, Any] | None:
    tool = settings.mcp_tool_resources_get.strip()
    kwargs = {"apiVersion": "v1", "kind": "Pod", "namespace": namespace, "name": name}
    prompt = (
        f"Get Pod {name!r} in namespace {namespace!r}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    text = _call_tool(client, connector, model_id, tool, kwargs, prompt)
    return _parse_resource_object(text)


def _pod_logs(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    namespace: str,
    pod_name: str,
    max_bytes: int,
    *,
    container: str | None = None,
) -> str:
    tool = settings.mcp_tool_pods_log.strip()
    kwargs: dict[str, Any] = {
        "namespace": namespace,
        "name": pod_name,
        "tail": settings.log_tail_lines,
    }
    if container:
        kwargs["container"] = container
    if settings.log_max_age_seconds is not None:
        kwargs["sinceSeconds"] = settings.log_max_age_seconds

    container_note = f" container {container!r}" if container else ""
    prompt = (
        f"Get logs for pod {pod_name!r} in namespace {namespace!r}{container_note} "
        f"(tail {settings.log_tail_lines}). "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}. "
        f"Always pass the container name for multi-container pods."
    )

    def _invoke(call_kwargs: dict[str, Any]) -> str:
        p = (
            f"Get logs for pod {pod_name!r} in namespace {namespace!r}"
            f"{(' container ' + repr(container)) if container else ''} "
            f"(tail {settings.log_tail_lines}). "
            f"Call the {tool} tool with these arguments: {json.dumps(call_kwargs)}"
        )
        return _call_tool(client, connector, model_id, tool, call_kwargs, p)

    try:
        raw = _invoke(kwargs)
    except RuntimeError as e:
        if "sinceSeconds" in kwargs:
            kwargs.pop("sinceSeconds", None)
            try:
                raw = _invoke(kwargs)
            except RuntimeError as e2:
                logger.warning("pods_log failed for %s/%s%s: %s", namespace, pod_name, container_note, e2)
                return f"(pods_log failed for {pod_name}{container_note}: {e2})"
        else:
            logger.warning("pods_log failed for %s/%s%s: %s", namespace, pod_name, container_note, e)
            return f"(pods_log failed for {pod_name}{container_note}: {e})"

    if not raw:
        return f"(no logs returned for {pod_name}{container_note})"
    lowered = raw.lower()
    if "a container name must be specified" in lowered or raw.startswith("failed to get pod"):
        return f"(pods_log failed for {pod_name}{container_note}: {raw.strip()})"
    if len(raw.encode("utf-8")) > max_bytes:
        raw = raw.encode("utf-8")[-max_bytes:].decode("utf-8", errors="replace")
        raw = "--- truncated ---\n" + raw
    return raw


def collect_pod_logs(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    pod: PodRef,
) -> PodLogSnapshot:
    """Fetch logs for every container on the pod via Kubernetes MCP."""
    connector = _openshift_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No OpenShift/Kubernetes connector for Rummager logs; check RUMMAGER_TOOL_GROUP_IDS="
            f"{settings.tool_group_ids!r}"
        )

    detail = _resources_get_pod(client, connector, model_id, settings, pod.namespace, pod.name)
    containers = _container_names_from_pod(detail) if detail else []
    phase = pod.phase
    uid = pod.uid
    if detail:
        md = detail.get("metadata") or {}
        if md.get("uid"):
            uid = str(md["uid"])
        st = detail.get("status") or {}
        if st.get("phase"):
            phase = str(st["phase"])

    budget = settings.per_container_log_budget
    chunks: list[str] = []
    targets: list[str | None] = list(containers) if containers else [None]
    for cname in targets:
        body = _pod_logs(
            client,
            connector,
            model_id,
            settings,
            pod.namespace,
            pod.name,
            budget,
            container=cname,
        )
        label = cname or "(default)"
        chunks.append(f"### Container `{label}`\n{body}")

    return PodLogSnapshot(
        namespace=pod.namespace,
        pod_name=pod.name,
        pod_uid=uid,
        phase=phase,
        container_logs=chunks,
    )
