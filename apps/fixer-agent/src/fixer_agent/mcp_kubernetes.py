from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from llama_stack_client import LlamaStackClient

from fixer_agent.config import Settings
from fixer_agent.observability import summarize_responses_response, trace_span
from fixer_agent.connector_tools import ConnectorInfo, list_connectors, resolve_connector
from fixer_agent.k8s_text import parse_resource_document, resource_list_from_mcp_text

logger = logging.getLogger(__name__)

TEKTON_API_VERSION = "tekton.dev/v1"
PIPELINERUN_KIND = "PipelineRun"
TASKRUN_KIND = "TaskRun"


@dataclass
class IncidentContext:
    namespace: str
    pipelinerun_name: str
    pipelinerun_uid: str
    pipelinerun_json: str
    failure_summary: str
    taskrun_summaries: list[str]
    pod_logs: list[str] = field(default_factory=list)


# --- Pure filtering helpers (ported from the standalone fixer-agent's k8s_tekton.py; no kube client) ---


def _is_pipelinerun_failed(obj: dict[str, Any]) -> bool:
    status = obj.get("status") or {}
    conditions = status.get("conditions") or []
    for c in conditions:
        if c.get("type") != "Succeeded":
            continue
        if c.get("status") == "False":
            return True
        if str(c.get("reason", "")).lower() == "failed":
            return True
    return False


def _pipeline_ref_name(pr: dict[str, Any]) -> str | None:
    spec = pr.get("spec") or {}
    ref = spec.get("pipelineRef") or {}
    n = ref.get("name")
    return str(n).strip() if n else None


def _resolved_pipeline_namespace(pr: dict[str, Any]) -> str:
    """Namespace where the referenced Pipeline CR lives (Tekton default: same as PipelineRun)."""
    spec = pr.get("spec") or {}
    ref = spec.get("pipelineRef") or {}
    ref_ns = ref.get("namespace")
    if ref_ns:
        return str(ref_ns)
    return str((pr.get("metadata") or {}).get("namespace") or "")


def pipelinerun_matches_configured_pipeline(
    pr: dict[str, Any],
    pipeline_name: str,
    pipeline_namespace: str | None,
) -> bool:
    """
    True if this run was started from the given Tekton Pipeline (pipelineRef.name).
    Inline-only spec.pipelineSpec (no pipelineRef.name) does not match.
    """
    ref_name = _pipeline_ref_name(pr)
    if not ref_name or ref_name != pipeline_name:
        return False
    if pipeline_namespace is not None:
        if _resolved_pipeline_namespace(pr) != pipeline_namespace:
            return False
    return True


def _parse_k8s_timestamp(iso: str) -> datetime | None:
    """Parse Kubernetes API RFC3339 timestamps to timezone-aware UTC."""
    s = iso.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        logger.warning("Unparseable timestamp: %r", iso)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def pipelinerun_completed_after(
    pr: dict[str, Any],
    not_before: datetime | None,
) -> bool:
    """
    If not_before is set, require status.completionTime strictly after not_before (UTC).

    Runs without a parseable completionTime are included (with a warning): kubectl list
    tables often omit ISO times, and dropping them silently misses real failures.
    """
    if not_before is None:
        return True
    name = str((pr.get("metadata") or {}).get("name") or "?")
    raw = (pr.get("status") or {}).get("completionTime")
    if not raw:
        logger.warning(
            "PipelineRun %s has no completionTime; including despite cursor %s",
            name,
            not_before.isoformat(),
        )
        return True
    completed = _parse_k8s_timestamp(str(raw))
    if completed is None:
        logger.warning(
            "PipelineRun %s has unparseable completionTime %r; including despite cursor %s",
            name,
            raw,
            not_before.isoformat(),
        )
        return True
    return completed > not_before


def pipelinerun_completion_within_max_age(
    pr: dict[str, Any],
    max_age_seconds: int | None,
) -> bool:
    """Backward-compatible helper: completion within the last max_age_seconds from now."""
    if max_age_seconds is None:
        return True
    not_before = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
    # Inclusive of the boundary for the old semantics (age <= max).
    raw = (pr.get("status") or {}).get("completionTime")
    if not raw:
        logger.warning(
            "PipelineRun %s has no completionTime; including in max-age window",
            (pr.get("metadata") or {}).get("name", "?"),
        )
        return True
    completed = _parse_k8s_timestamp(str(raw))
    if completed is None:
        return True
    age_sec = (datetime.now(timezone.utc) - completed).total_seconds()
    if age_sec < 0:
        return True
    return age_sec <= max_age_seconds


def _failure_message(obj: dict[str, Any]) -> str:
    status = obj.get("status") or {}
    conditions = status.get("conditions") or []
    parts: list[str] = []
    for c in conditions:
        parts.append(
            json.dumps(
                {
                    "type": c.get("type"),
                    "status": c.get("status"),
                    "reason": c.get("reason"),
                    "message": c.get("message"),
                },
                indent=2,
            )
        )
    return "\n".join(parts) if parts else "(no conditions)"


def _taskrun_brief(tr: dict[str, Any]) -> str:
    md = tr.get("metadata") or {}
    name = md.get("name", "?")
    status = tr.get("status") or {}
    conditions = status.get("conditions") or []
    cond_txt = json.dumps(conditions, indent=2, default=str)
    pod = status.get("podName")
    return f"### TaskRun {name}\npodName: {pod}\nconditions:\n{cond_txt}"


def _taskrun_log_containers(tr: dict[str, Any]) -> list[str]:
    """
    Container names to fetch logs for (Tekton Task pods are multi-container).

    Prefer step containers that exited non-zero; otherwise all step containers.
    Falls back to [] so the caller can try pods_log without a container (single-container pods).
    """
    status = tr.get("status") or {}
    steps = status.get("steps") or []
    failed: list[str] = []
    all_steps: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        container = step.get("container") or step.get("name")
        if not container:
            continue
        name = str(container).strip()
        if not name:
            continue
        all_steps.append(name)
        term = step.get("terminated") or {}
        exit_code = term.get("exitCode")
        if exit_code is not None and int(exit_code) != 0:
            failed.append(name)
        elif str(term.get("reason") or "").lower() in ("error", "failed"):
            failed.append(name)
    return failed or all_steps


# --- MCP (openshift connector) plumbing ---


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
    """
    Collect successful MCP tool output strings from a Responses API payload.

    When the model retries a tool, the response may contain both a failed and a
    successful ``mcp_call``. Prefer successes; only raise if every call for this
    tool failed (or none produced output).
    """
    texts: list[str] = []
    errors: list[Any] = []

    def walk(obj: Any) -> None:
        if obj is None:
            return
        if hasattr(obj, "model_dump"):
            obj = obj.model_dump(mode="python")
        if isinstance(obj, dict):
            if obj.get("type") == "mcp_call" and obj.get("name") == tool_name:
                err = obj.get("error")
                out = obj.get("output")
                if err:
                    errors.append(err)
                elif isinstance(out, str) and out.strip():
                    texts.append(out)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(getattr(response, "output", None))
    walk(_response_to_plain(response))

    if texts:
        return texts

    # Do not fall back to model output_text: it is often prose about the tool
    # ("The tool returned an empty array…") and breaks YAML/table parsers.
    if errors:
        raise RuntimeError(f"MCP tool {tool_name!r} failed via Llama Stack: {errors[0]}")
    return []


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
    response = _invoke_mcp_tool_via_responses(
        client, connector, model_id, tool_name, prompt, trace=trace
    )
    return _first_mcp_output_text(_collect_mcp_call_outputs(response, tool_name))


def _parse_resource_object(text: str) -> dict[str, Any] | None:
    data = parse_resource_document(text)
    if isinstance(data, dict):
        for k in ("resource", "object", "result", "data"):
            v = data.get(k)
            if isinstance(v, dict) and ("metadata" in v or "kind" in v):
                return v
        # Require a Kubernetes-shaped object; reject model prose / random dicts.
        if "metadata" in data or data.get("kind") or data.get("apiVersion"):
            return data
    return None


def _resource_name(obj: dict[str, Any]) -> str:
    return str((obj.get("metadata") or {}).get("name") or "").strip()


def _hydrate_resource(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    *,
    api_version: str,
    kind: str,
    namespace: str,
    name: str,
) -> dict[str, Any] | None:
    detail = _resources_get_optional(
        client,
        connector,
        model_id,
        settings,
        api_version=api_version,
        kind=kind,
        namespace=namespace,
        name=name,
    )
    if detail is None:
        return None
    got = _resource_name(detail)
    if got and got != name:
        logger.warning(
            "resources_get for %s %s/%s returned mismatched name %r; ignoring",
            kind,
            namespace,
            name,
            got,
        )
        return None
    if not got:
        logger.warning(
            "resources_get for %s %s/%s returned object without metadata.name; ignoring",
            kind,
            namespace,
            name,
        )
        return None
    return detail


def _resources_get(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    *,
    api_version: str,
    kind: str,
    namespace: str,
    name: str,
) -> dict[str, Any] | None:
    tool = settings.mcp_tool_resources_get.strip()
    kwargs = {"apiVersion": api_version, "kind": kind, "namespace": namespace, "name": name}
    prompt = (
        f"Get the {kind} named {name!r} in namespace {namespace!r} (apiVersion {api_version!r}). "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    text = _call_tool(client, connector, model_id, tool, kwargs, prompt)
    return _parse_resource_object(text)


def _resources_get_optional(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    *,
    api_version: str,
    kind: str,
    namespace: str,
    name: str,
) -> dict[str, Any] | None:
    """Like ``_resources_get`` but logs and returns None on MCP/tool failure."""
    try:
        return _resources_get(
            client,
            connector,
            model_id,
            settings,
            api_version=api_version,
            kind=kind,
            namespace=namespace,
            name=name,
        )
    except Exception as e:
        logger.warning(
            "resources_get failed for %s %s/%s: %s",
            kind,
            namespace,
            name,
            e,
        )
        return None


def list_failed_pipelineruns(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    *,
    not_before: datetime | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    List failed PipelineRuns in the watched namespace via the openshift (Kubernetes) MCP connector.

    When ``not_before`` is set, only runs with status.completionTime strictly after that
    instant are returned (watermark / cursor semantics). When ``not_before`` is None and
    ``max_completion_age_seconds`` is set, fall back to a sliding window from now (legacy).
    When both are unset/None, no completion-time filter is applied.

    ``now`` is used to convert kubectl relative COMPLETIONTIME ages into absolute timestamps.
    """
    clock = now or datetime.now(timezone.utc)
    connector = _openshift_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No OpenShift/Kubernetes connector for Fixer poll; check FIXER_TOOL_GROUP_IDS="
            f"{settings.tool_group_ids!r} and gateway connectors."
        )

    tool = settings.mcp_tool_resources_list.strip()
    kwargs: dict[str, Any] = {
        "apiVersion": TEKTON_API_VERSION,
        "kind": PIPELINERUN_KIND,
        "namespace": settings.kubernetes_namespace,
    }
    prompt = (
        f"List Tekton PipelineRun resources in namespace {settings.kubernetes_namespace!r}. "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    text = _call_tool(client, connector, model_id, tool, kwargs, prompt, trace=False)
    # kubectl-mcp resources_list returns a kubectl table (not JSON); synthesize then hydrate.
    items = resource_list_from_mcp_text(
        text,
        default_namespace=settings.kubernetes_namespace,
        now=clock,
    )
    logger.info(
        "resources_list PipelineRun: parsed %s item(s) from MCP output (len=%s)",
        len(items),
        len(text or ""),
    )

    failed = [item for item in items if _is_pipelinerun_failed(item)]
    matched = [
        item
        for item in failed
        if pipelinerun_matches_configured_pipeline(
            item, settings.pipeline_name, settings.pipeline_namespace
        )
    ]
    if len(matched) < len(failed):
        logger.info(
            "Filtered failed PipelineRuns: %s match pipeline %r (namespace filter: %s), %s ignored",
            len(matched),
            settings.pipeline_name,
            settings.pipeline_namespace or "any",
            len(failed) - len(matched),
        )

    # Apply the completion window on list-derived times first so we only hydrate eligible runs.
    if not_before is not None:
        eligible = [item for item in matched if pipelinerun_completed_after(item, not_before)]
        logger.info(
            "Completion cursor: %s of %s failed runs completed after %s",
            len(eligible),
            len(matched),
            not_before.isoformat(),
        )
        for item in matched:
            if item in eligible:
                continue
            md = item.get("metadata") or {}
            logger.info(
                "Skipping %s: completionTime %s not after %s",
                md.get("name"),
                (item.get("status") or {}).get("completionTime"),
                not_before.isoformat(),
            )
        to_hydrate = eligible
    else:
        to_hydrate = [
            item
            for item in matched
            if pipelinerun_completion_within_max_age(item, settings.max_completion_age_seconds)
        ]
        if settings.max_completion_age_seconds is not None and len(to_hydrate) < len(matched):
            logger.info(
                "Completion-time window (%ss): %s of %s failed runs still eligible",
                settings.max_completion_age_seconds,
                len(to_hydrate),
                len(matched),
            )

    hydrated: list[dict[str, Any]] = []
    for item in to_hydrate:
        md = item.get("metadata") or {}
        name = str(md.get("name") or "").strip()
        namespace = str(md.get("namespace") or settings.kubernetes_namespace).strip()
        if not name:
            continue
        detail = _hydrate_resource(
            client,
            connector,
            model_id,
            settings,
            api_version=TEKTON_API_VERSION,
            kind=PIPELINERUN_KIND,
            namespace=namespace,
            name=name,
        )
        if detail is None:
            logger.warning("resources_get failed for PipelineRun %s/%s; using list summary", namespace, name)
            hydrated.append(item)
            continue
        # Prefer API completionTime; keep list-derived estimate if hydrate omitted it.
        list_ct = (item.get("status") or {}).get("completionTime")
        detail_status = detail.setdefault("status", {})
        if list_ct and not detail_status.get("completionTime"):
            detail_status["completionTime"] = list_ct
        hydrated.append(detail)

    if not_before is None:
        return hydrated

    # Re-check with hydrated timestamps when the API provided a more precise value.
    windowed: list[dict[str, Any]] = []
    for item in hydrated:
        if pipelinerun_completed_after(item, not_before):
            windowed.append(item)
        else:
            md = item.get("metadata") or {}
            logger.info(
                "Skipping %s after hydrate: completionTime %s not after %s",
                md.get("name"),
                (item.get("status") or {}).get("completionTime"),
                not_before.isoformat(),
            )
    return windowed


def _list_taskruns_for_pipelinerun(
    client: LlamaStackClient,
    connector: ConnectorInfo,
    model_id: str,
    settings: Settings,
    namespace: str,
    pr_name: str,
) -> list[dict[str, Any]]:
    tool = settings.mcp_tool_resources_list.strip()
    label_selector = f"tekton.dev/pipelineRun={pr_name}"
    kwargs = {
        "apiVersion": TEKTON_API_VERSION,
        "kind": TASKRUN_KIND,
        "namespace": namespace,
        "labelSelector": label_selector,
    }
    prompt = (
        f"List Tekton TaskRun resources in namespace {namespace!r} for PipelineRun {pr_name!r} "
        f"(labelSelector {label_selector!r}). Call the {tool} tool with these arguments: {json.dumps(kwargs)}"
    )
    try:
        text = _call_tool(client, connector, model_id, tool, kwargs, prompt)
    except Exception as e:
        logger.warning("resources_list TaskRuns failed for PipelineRun %s/%s: %s", namespace, pr_name, e)
        return []
    summaries = resource_list_from_mcp_text(text, default_namespace=namespace)
    hydrated: list[dict[str, Any]] = []
    for item in summaries:
        md = item.get("metadata") or {}
        name = str(md.get("name") or "").strip()
        ns = str(md.get("namespace") or namespace).strip()
        if not name:
            continue
        detail = _hydrate_resource(
            client,
            connector,
            model_id,
            settings,
            api_version=TEKTON_API_VERSION,
            kind=TASKRUN_KIND,
            namespace=ns,
            name=name,
        )
        hydrated.append(detail if detail is not None else item)
    return hydrated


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
    kwargs: dict[str, Any] = {"namespace": namespace, "name": pod_name, "tail": 5000}
    if container:
        kwargs["container"] = container
    container_note = f" container {container!r}" if container else ""
    prompt = (
        f"Get logs for pod {pod_name!r} in namespace {namespace!r}{container_note} (tail 5000 lines). "
        f"Call the {tool} tool with these arguments: {json.dumps(kwargs)}. "
        f"Tekton Task pods have multiple containers — always pass the container name when known."
    )
    try:
        raw = _call_tool(client, connector, model_id, tool, kwargs, prompt)
    except RuntimeError as e:
        logger.warning(
            "pods_log failed for %s/%s%s: %s",
            namespace,
            pod_name,
            container_note,
            e,
        )
        return f"(pods_log failed for pod {pod_name}{container_note}: {e})"
    if not raw:
        return f"(no logs returned for pod {pod_name}{container_note})"
    # MCP sometimes returns a textual failure instead of raising via Llama Stack.
    lowered = raw.lower()
    if "a container name must be specified" in lowered or raw.startswith("failed to get pod"):
        logger.warning("pods_log returned error text for %s/%s%s: %s", namespace, pod_name, container_note, raw[:300])
        return f"(pods_log failed for pod {pod_name}{container_note}: {raw.strip()})"
    if len(raw.encode("utf-8")) > max_bytes:
        raw = raw.encode("utf-8")[-max_bytes:].decode("utf-8", errors="replace")
        raw = "--- truncated ---\n" + raw
    return raw


def build_incident_context_via_mcp(
    client: LlamaStackClient,
    settings: Settings,
    model_id: str,
    pipelinerun_summary: dict[str, Any],
) -> IncidentContext:
    """
    Build the failure context an LLM needs to root-cause a Tekton failure, entirely via the
    openshift (Kubernetes) MCP connector: PipelineRun detail, its TaskRuns, and their pod logs.
    """
    connector = _openshift_connector(client, settings)
    if not connector:
        raise RuntimeError(
            f"No OpenShift/Kubernetes connector for Fixer; check FIXER_TOOL_GROUP_IDS="
            f"{settings.tool_group_ids!r} and gateway connectors."
        )

    md = pipelinerun_summary.get("metadata") or {}
    name = str(md.get("name") or "").strip()
    namespace = str(md.get("namespace") or settings.kubernetes_namespace).strip()
    uid = str(md.get("uid") or "").strip()
    if not name:
        raise RuntimeError(
            f"PipelineRun summary in {namespace!r} is missing metadata.name "
            f"(MCP hydrate likely returned non-resource content)"
        )

    # List hydration often already fetched the full object; avoid a redundant MCP get
    # (LLM-mediated calls are flaky and previously aborted the whole poll on Error code 1).
    status = pipelinerun_summary.get("status") or {}
    spec = pipelinerun_summary.get("spec") or {}
    already_detailed = bool(
        uid
        and (status.get("pipelineSpec") or spec.get("params") is not None)
        and (status.get("conditions") or status.get("completionTime"))
    )
    if already_detailed:
        detail = pipelinerun_summary
    else:
        detail = (
            _hydrate_resource(
                client,
                connector,
                model_id,
                settings,
                api_version=TEKTON_API_VERSION,
                kind=PIPELINERUN_KIND,
                namespace=namespace,
                name=name,
            )
            or pipelinerun_summary
        )
        uid = str((detail.get("metadata") or {}).get("uid") or uid or name)
    if not uid:
        uid = name

    pr_json = json.dumps(detail, indent=2, sort_keys=True, default=str)
    if len(pr_json.encode("utf-8")) > settings.pipelinerun_yaml_max_bytes:
        pr_json = (
            pr_json.encode("utf-8")[: settings.pipelinerun_yaml_max_bytes].decode(
                "utf-8", errors="replace"
            )
            + "\n--- truncated ---\n"
        )

    taskruns = _list_taskruns_for_pipelinerun(client, connector, model_id, settings, namespace, name)
    summaries = [_taskrun_brief(tr) for tr in taskruns]

    logs: list[str] = []
    # Budget across TaskRuns × containers (failed steps first).
    container_targets = 0
    for tr in taskruns:
        if not (tr.get("status") or {}).get("podName"):
            continue
        targets = _taskrun_log_containers(tr)
        container_targets += max(len(targets), 1)
    per_pod_budget = max(settings.log_truncate_bytes // max(container_targets, 1), 8192)

    for tr in taskruns:
        st = tr.get("status") or {}
        pod_name = st.get("podName")
        if not pod_name:
            continue
        tr_md = tr.get("metadata") or {}
        tr_name = tr_md.get("name", pod_name)
        containers = _taskrun_log_containers(tr) or [None]
        for container in containers:
            body = _pod_logs(
                client,
                connector,
                model_id,
                settings,
                namespace,
                pod_name,
                per_pod_budget,
                container=container,
            )
            label = f"{pod_name}/{container}" if container else pod_name
            logs.append(f"### Logs for TaskRun {tr_name} (pod {label})\n{body}")

    return IncidentContext(
        namespace=namespace,
        pipelinerun_name=name,
        pipelinerun_uid=uid,
        pipelinerun_json=pr_json,
        failure_summary=_failure_message(detail),
        taskrun_summaries=summaries,
        pod_logs=logs,
    )
