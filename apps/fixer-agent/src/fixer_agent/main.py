from __future__ import annotations

import json
import logging
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from llama_stack_client import LlamaStackClient

from fixer_agent.config import McpRegistration, Settings
from fixer_agent.connector_tools import (
    _stack_http_client,
    list_connectors,
    resolve_connector,
)
from fixer_agent.git_repo import GitSource, discover_git_source, owner_repo_from_clone_url, param_or_default

from fixer_agent.llama_tools import run_tool_assisted_fix
from fixer_agent.observability import init_mlflow, trace_span
from fixer_agent.mcp_github import create_pull_request_via_mcp
from fixer_agent.mcp_kubernetes import (
    IncidentContext,
    _parse_k8s_timestamp,
    build_incident_context_via_mcp,
    list_failed_pipelineruns,
)
from fixer_agent.state_store import StateStore

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are **Fixer**, an automated CI-repair agent running inside an OpenShift agentic
software factory.

You are given a failed Tekton **PipelineRun** — status/conditions, TaskRun summaries, pod logs, and the
PipelineRun object — gathered via the **Kubernetes MCP** tools (openshift connector) through the Llama
Stack gateway. The agent has **no direct network access to GitHub or the Kubernetes API**; only to
**Llama Stack** (`LLAMA_STACK_BASE_URL`). All repository reads/writes go through **GitHub MCP**; any
extra cluster context goes through **Kubernetes MCP**. A local workspace directory is **empty staging
only** — there is no git clone.

Your goals:
1. Identify the root cause of the failure using the pod logs, TaskRun status, and PipelineRun object
   already provided below.
2. Use **GitHub MCP** (e.g. `get_file_contents`) to read the repository at the PR base branch given
   below — verify actual file contents, do not guess them.
3. If more cluster context would help (other resources, more pod logs), use the **Kubernetes MCP**
   tools; they are read-only for this agent.
4. Stage your fix locally with `workspace_read_file` / `workspace_write_file` / `workspace_list_files`
   if that helps you organize the change, then **publish the fix via GitHub MCP**: create a branch,
   push the changed files (`push_files` or `create_or_update_file`), and open a pull request.
   GitHub authentication is handled by the GitHub MCP server, not by this application.

Constraints:
- Prefer small, reviewable changes; do not refactor unrelated code.
- Do not commit secrets or credentials.
- The pull request **base** must be the branch given below (the branch this PipelineRun built from) —
  never assume `main` unless that branch is literally `main`.
- After you believe the fix is complete and (unless this is a dry run) a pull request has been opened,
  summarize the root cause and the fix in plain language, including the PR link if you have it.
"""


def _mcp_registrations_for_startup(
    client: LlamaStackClient,
    settings: Settings,
) -> list[McpRegistration]:
    registrations = settings.parsed_mcp_registrations()
    if registrations:
        return registrations

    connectors = list_connectors(client)
    out: list[McpRegistration] = []
    for gid in settings.tool_group_id_list:
        connector = resolve_connector(gid, connectors)
        if not connector:
            logger.warning(
                "No connector for tool group %r at startup; poll invoke may fail until toolgroups are registered",
                gid,
            )
            continue
        out.append(
            McpRegistration(
                toolgroup_id=gid,
                provider_id="model-context-protocol",
                mcp_uri=connector.url,
            )
        )
    return out


def _register_mcp_endpoints(client: LlamaStackClient, settings: Settings) -> None:
    registrations = _mcp_registrations_for_startup(client, settings)
    if not registrations:
        return

    for reg in registrations:
        try:
            if hasattr(client, "toolgroups"):
                client.toolgroups.register(
                    toolgroup_id=reg.toolgroup_id,
                    provider_id=reg.provider_id,
                    mcp_endpoint={"uri": reg.mcp_uri},
                )
            else:
                with _stack_http_client(client) as http:
                    resp = http.post(
                        "/v1/toolgroups",
                        json={
                            "toolgroup_id": reg.toolgroup_id,
                            "provider_id": reg.provider_id,
                            "mcp_endpoint": {"uri": reg.mcp_uri},
                        },
                    )
                    resp.raise_for_status()
            logger.info("Registered MCP toolgroup %s", reg.toolgroup_id)
        except Exception as e:
            logger.warning(
                "Could not register MCP toolgroup %s (may already exist): %s",
                reg.toolgroup_id,
                e,
            )


def _resolve_model_id(client: LlamaStackClient, configured: str | None) -> str:
    if configured:
        return configured
    models = client.models.list()
    if not models:
        raise RuntimeError("LLAMA_STACK_MODEL_ID is unset and Llama Stack returned no models")
    mid = models[0].id
    logger.info("Using first available Llama Stack model: %s", mid)
    return mid


def _extract_pr_url(text: str) -> str | None:
    m = re.search(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+", text, re.I)
    return m.group(0) if m else None


def _build_user_prompt(
    ctx: IncidentContext,
    src: GitSource,
    repo_path: Path,
    branch_hint: str,
) -> str:
    pr_base = (src.default_branch_hint or "").strip() or "(PipelineRun spec.params git-revision)"
    logs_blob = "\n\n".join(ctx.pod_logs) if ctx.pod_logs else "(no pod logs collected)"
    tasks_blob = "\n\n".join(ctx.taskrun_summaries) if ctx.taskrun_summaries else "(no taskruns)"
    return f"""## PipelineRun (via Kubernetes MCP)
Namespace: {ctx.namespace}
Name: {ctx.pipelinerun_name}
UID: {ctx.pipelinerun_uid}

### Status / conditions
{ctx.failure_summary}

### TaskRuns
{tasks_blob}

### Pod logs
{logs_blob}

### PipelineRun object (JSON, via Kubernetes MCP)
```json
{ctx.pipelinerun_json}
```

## Repository
- **owner:** `{src.owner}`
- **repo:** `{src.repo}`
- **PR base (merge target):** `{pr_base}`

## Local workspace
Path on disk: `{repo_path}` (empty staging only; no git clone — use GitHub MCP `get_file_contents` to
read the repository, `workspace_write_file` to stage your patch if useful)

Use GitHub MCP tools to inspect `{src.owner}/{src.repo}` at `{pr_base}`, then publish your fix via GitHub
MCP: create a branch (suggested name `{branch_hint}`), push the changed files, and open a pull request
whose **base** is **`{pr_base}`** — not `main` unless `{pr_base}` is literally `main`.
Then write a short summary of the root cause and the fix (include the PR link if you have it).
"""


def process_failed_run(
    settings: Settings,
    state: StateStore,
    client: LlamaStackClient,
    model_id: str,
    pr_summary: dict[str, Any],
) -> dict[str, Any]:
    ctx = build_incident_context_via_mcp(client, settings, model_id, pr_summary)
    if ctx.pipelinerun_name in ("", "unknown") or ctx.pipelinerun_uid in ("", "unknown"):
        logger.warning(
            "Refusing to process PipelineRun with unknown identity; will retry next poll"
        )
        return {"status": "skipped", "reason": "unknown_identity"}
    if state.is_processed(ctx.pipelinerun_uid):
        return {"status": "skipped", "reason": "already_processed", "pipelinerun": ctx.pipelinerun_name}

    # Prefer the hydrated PipelineRun (list summaries from MCP tables lack spec.params).
    src = None
    try:
        detail = json.loads(ctx.pipelinerun_json)
        if isinstance(detail, dict):
            src = discover_git_source(detail)
    except json.JSONDecodeError:
        pass
    if not src:
        src = discover_git_source(pr_summary)
    if not src and settings.git_clone_url:
        parsed = owner_repo_from_clone_url(settings.git_clone_url)
        if parsed:
            owner, repo = parsed
            revision = None
            try:
                detail = json.loads(ctx.pipelinerun_json)
                if isinstance(detail, dict):
                    revision = param_or_default(detail, "git-revision")
            except json.JSONDecodeError:
                pass
            revision = revision or settings.git_branch
            src = GitSource(
                owner=owner,
                repo=repo,
                clone_url=settings.git_clone_url.strip(),
                revision=revision,
                default_branch_hint=revision,
            )
            logger.info(
                "Using configured git clone URL fallback for PipelineRun %s/%s → %s/%s",
                ctx.namespace,
                ctx.pipelinerun_name,
                owner,
                repo,
            )
    if not src:
        logger.warning(
            "PipelineRun %s/%s: could not resolve GitHub repo from params/annotations; skipping",
            ctx.namespace,
            ctx.pipelinerun_name,
        )
        state.mark_processed(
            ctx.pipelinerun_uid,
            {"reason": "no_git_metadata", "pipelinerun": ctx.pipelinerun_name},
        )
        return {
            "status": "skipped",
            "reason": "no_git_metadata",
            "pipelinerun": ctx.pipelinerun_name,
        }

    ws = Path(settings.workspace_root) / ctx.pipelinerun_uid
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)
    logger.info("Prepared empty workspace at %s (GitHub access via Llama Stack MCP only)", ws)

    branch_hint = f"{settings.pr_branch_prefix}/{ctx.pipelinerun_name}"[:250]
    user_prompt = _build_user_prompt(ctx, src, ws, branch_hint)

    logger.info(
        "Invoking Llama Stack (model=%s) for PipelineRun %s/%s",
        model_id,
        ctx.namespace,
        ctx.pipelinerun_name,
    )
    try:
        llm_summary = run_tool_assisted_fix(
            client=client,
            model_id=model_id,
            tool_group_ids=settings.tool_group_id_list,
            repo_root=ws,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            max_iterations=settings.max_llm_iterations,
            dry_run=settings.dry_run_no_pr,
        )
    except Exception:
        logger.exception("Llama Stack run failed for %s/%s", ctx.namespace, ctx.pipelinerun_name)
        state.mark_processed(
            ctx.pipelinerun_uid,
            {"reason": "llm_error", "pipelinerun": ctx.pipelinerun_name},
        )
        return {
            "status": "llm_failed",
            "pipelinerun": ctx.pipelinerun_name,
        }
    finally:
        if ws.exists():
            try:
                shutil.rmtree(ws)
            except OSError as e:
                logger.warning("Could not remove workspace %s: %s", ws, e)

    logger.info("Model finished with summary (excerpt): %s", llm_summary[:2000])

    pr_url = _extract_pr_url(llm_summary)
    pr_via = "github_mcp"

    if settings.dry_run_no_pr:
        logger.info("FIXER_DRY_RUN_NO_PR set; recording dry-run outcome for %s", ctx.pipelinerun_name)
        pr_url = None
        pr_via = "dry_run"
    elif not pr_url:
        base = (src.default_branch_hint or "").strip() or "main"
        pr_title = f"fix(ci): Tekton failure for {ctx.pipelinerun_name}"[:250]
        pr_body = (
            f"Automated fix proposal from **Fixer**.\n\n"
            f"PipelineRun: `{ctx.namespace}/{ctx.pipelinerun_name}` (UID `{ctx.pipelinerun_uid}`)\n\n"
            f"### Model summary\n\n{llm_summary}\n"
        )
        try:
            pr_url = create_pull_request_via_mcp(
                client,
                settings,
                model_id,
                owner=src.owner,
                repo=src.repo,
                title=pr_title,
                body=pr_body,
                head=branch_hint,
                base=base,
            )
            pr_via = "github_mcp_post_loop"
        except Exception:
            logger.exception(
                "MCP create pull request fallback failed for %s/%s (branch may not exist on remote)",
                src.owner,
                src.repo,
            )

    logger.info("Pull request result: %s", pr_url or "(none; see MCP / model summary)")
    state.mark_processed(
        ctx.pipelinerun_uid,
        {
            "pipelinerun": ctx.pipelinerun_name,
            "repository": f"{src.owner}/{src.repo}",
            "pull_request": pr_url,
            "pr_via": pr_via,
        },
    )
    result: dict[str, Any] = {
        "status": "completed",
        "pipelinerun": ctx.pipelinerun_name,
    }
    if pr_url:
        result["pull_request"] = pr_url
    return result


def run_forever(settings: Settings, state: StateStore) -> None:
    client = LlamaStackClient(
        base_url=settings.llama_stack_base_url,
        api_key=settings.llama_stack_api_key,
        timeout=600.0,
    )
    model_id: str | None = None
    while model_id is None:
        try:
            _register_mcp_endpoints(client, settings)
            model_id = _resolve_model_id(client, settings.llama_stack_model_id)
        except Exception:
            logger.exception(
                "Cannot reach Llama Stack at %s; retrying in %ss",
                settings.llama_stack_base_url,
                settings.poll_interval_seconds,
            )
            time.sleep(settings.poll_interval_seconds)

    while True:
        try:
            poll_started = datetime.now(timezone.utc)
            not_before = _completion_not_before(settings, state, poll_started)
            if not_before is not None:
                logger.info(
                    "Poll window: failures completing after %s through %s",
                    not_before.isoformat(),
                    poll_started.isoformat(),
                )
            failed = list_failed_pipelineruns(
                client, settings, model_id, not_before=not_before, now=poll_started
            )
            if failed:
                logger.info(
                    "Poll: %s failed PipelineRun(s) in %s matching pipeline %s",
                    len(failed),
                    settings.kubernetes_namespace,
                    settings.pipeline_name,
                )
            else:
                logger.info(
                    "Poll: no matching failed PipelineRuns in %s; sleeping %ss",
                    settings.kubernetes_namespace,
                    settings.poll_interval_seconds,
                )
            for pr_obj in failed:
                try:
                    pr_name = ((pr_obj.get("metadata") or {}).get("name") or "?")
                    with trace_span(
                        "fixer.process_failed_run",
                        span_type="AGENT",
                        inputs={"pipelinerun": pr_name},
                        pipelinerun=pr_name,
                    ) as trace:
                        result = process_failed_run(
                            settings, state, client, model_id, pr_obj
                        )
                        trace.set_outputs(result)
                except Exception:
                    name = ((pr_obj.get("metadata") or {}).get("name") or "?")
                    logger.exception("Failed processing PipelineRun %s; continuing poll", name)
            # Advance watermark to poll start so failures during this cycle remain eligible next time.
            if settings.max_completion_age_seconds is not None:
                state.set_completion_cursor(poll_started.isoformat())
        except Exception:
            logger.exception("Poll iteration failed")

        time.sleep(settings.poll_interval_seconds)


def _completion_not_before(
    settings: Settings,
    state: StateStore,
    poll_started: datetime,
) -> datetime | None:
    """
    Lower bound for completionTime (exclusive).

    When FIXER_MAX_COMPLETION_AGE_SECONDS is unset, time filtering is disabled.
    Otherwise prefer the persisted cursor from the previous poll; on cold start use
    now minus that lookback.
    """
    if settings.max_completion_age_seconds is None:
        return None

    raw = state.get_completion_cursor()
    if raw:
        parsed = _parse_k8s_timestamp(raw)
        if parsed is not None:
            return parsed
        logger.warning("Ignoring unparseable completion_cursor %r", raw)

    return poll_started - timedelta(seconds=settings.max_completion_age_seconds)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    settings = Settings()
    init_mlflow("fixer-agent")
    if settings.github_token:
        logger.warning(
            "GITHUB_TOKEN is set but ignored: Fixer has no direct GitHub network access; "
            "use GitHub MCP via Llama Stack only"
        )
    state = StateStore(settings.state_file_path)
    run_forever(settings, state)


if __name__ == "__main__":
    main()
