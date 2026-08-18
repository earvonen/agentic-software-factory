from __future__ import annotations

import logging
import re
import shutil
import sys
import time
from typing import Any
from pathlib import Path

from llama_stack_client import LlamaStackClient

from developer_agent.config import McpRegistration, Settings
from developer_agent.connector_tools import (
    _stack_http_client,
    list_connectors,
    resolve_connector,
)
from developer_agent.git_repo import GitSource, git_source_from_clone_url
from developer_agent.handoff_client import notify_handoff
from developer_agent.handoff_server import HandoffQueue, start_handoff_server
from developer_agent.mcp_github import (
    GitHubIssue,
    create_pull_request_via_mcp,
    get_issue_via_mcp,
    list_open_labeled_issues_via_mcp,
)
from developer_agent.llama_tools import run_tool_assisted_fix
from developer_agent.observability import init_mlflow, trace_span
from developer_agent.state_store import StateStore

logger = logging.getLogger(__name__)

def build_system_prompt(owner: str, repo: str, branch: str) -> str:
    return f"""You are an expert software engineer running inside **Developer**, an automated coding agent.

You are given a **GitHub issue** for repository **`{owner}/{repo}`** (branch **`{branch}`**). A **local workspace**
directory is available for staging edits via workspace tools. The agent has **no direct network access to GitHub**;
all repository reads and publishes go through **GitHub MCP** via the Llama Stack gateway.

**Repository scope (mandatory):** You may **only** read or modify **`{owner}/{repo}`**. Every GitHub MCP tool call
must use `owner="{owner}"` and `repo="{repo}"`. Do **not** search for other repositories, fork, or create repos.

Your goals:
1. Understand the task from the issue. Ask yourself what code or documentation changes are needed.
2. Use **GitHub MCP tools** for **`{owner}/{repo}`** to read existing files, branches, and context. Use
   `workspace_list_files`, `workspace_read_file`, and `workspace_write_file` to stage edits locally when helpful.
3. Implement the task with **minimal, correct changes**—prefer small, reviewable diffs.
4. When work is ready, publish to **`{owner}/{repo}`** using **GitHub MCP** (e.g. create a branch, push files,
   open a pull request). The PR **base** (merge target) must be **`{branch}`**—not `main` unless `{branch}` is
   literally `main`.

If a **Kubernetes MCP** tool group is present, ignore it unless the issue explicitly requires cluster work.

Constraints:
- Prefer small, reviewable changes; do not refactor unrelated code.
- Do not commit secrets or credentials.
- When finished, summarize what you implemented and include the PR link if you have it.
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


def _issue_matches_repo(issue: GitHubIssue, owner: str, repo: str) -> bool:
    if not issue.html_url:
        return True
    m = re.search(r"github\.com/([^/]+)/([^/]+)/issues/", issue.html_url, re.I)
    if not m:
        return True
    return m.group(1).lower() == owner.lower() and m.group(2).lower() == repo.lower()


def _issue_workspace_key(issue: GitHubIssue) -> str:
    return str(issue.number)


def _extract_pr_url(text: str) -> str | None:
    m = re.search(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+", text, re.I)
    return m.group(0) if m else None


def _extract_pr_number(url: str | None) -> int | None:
    if not url:
        return None
    m = re.search(r"/pull/(\d+)", url, re.I)
    if not m:
        return None
    return int(m.group(1))


def _maybe_notify_review(settings: Settings, pr_url: str | None) -> None:
    if not settings.event_handoff:
        return
    pr_number = _extract_pr_number(pr_url)
    if pr_number is None:
        logger.warning(
            "Event handoff on but no PR number to notify Review (pr_url=%r)",
            pr_url,
        )
        return
    notify_handoff(
        settings.review_handoff_url,
        {"kind": "pull", "number": pr_number},
    )


def _build_user_prompt(
    issue: GitHubIssue,
    repo_path: Path,
    branch_hint: str,
    base_branch: str,
    issue_label: str,
    owner: str,
    repo: str,
) -> str:
    body = (issue.body or "").strip() or "(no description provided)"
    return f"""## GitHub issue

- **Number:** #{issue.number}
- **URL:** {issue.html_url}
- **Repository (mandatory):** `{owner}/{repo}`
- **Filter label:** `{issue_label}`

### Title
{issue.title}

### Body
{body}

## Local workspace
Path on disk: `{repo_path}` (empty staging area; no git clone — use GitHub MCP to read remote files)
Configured branch (**PR base**): **`{base_branch}`**
Target repository: **`{owner}/{repo}`** — do not use any other GitHub owner or repository.

Use **GitHub MCP** for all reads and publishes on `{owner}/{repo}`. Use workspace tools to stage file contents
before pushing via MCP if helpful.

When your changes are ready, publish on **`{owner}/{repo}`** with suggested head branch name `{branch_hint}`.
The PR **base** **must** be **`{base_branch}`**.

In the PR description, **reference issue #{issue.number}** (e.g. `Fixes #{issue.number}` or `Closes #{issue.number}`
if appropriate, otherwise explain how the change addresses the issue and link #{issue.number}).

Then write a short summary of the implementation (include the PR link if you have it).
"""


def process_github_issue(
    settings: Settings,
    state: StateStore,
    client: LlamaStackClient,
    model_id: str,
    src: GitSource,
    issue: GitHubIssue,
    issue_key: str,
) -> str | None:
    ws = Path(settings.workspace_root) / issue_key
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)
    logger.info("Prepared empty workspace at %s (GitHub access via Llama Stack MCP only)", ws)

    safe_title = "".join(c if c.isalnum() or c in "-_" else "-" for c in issue.title)[:80].strip("-")
    branch_hint = f"{settings.pr_branch_prefix}/issue-{issue.number}-{safe_title}"[:250]
    user_prompt = _build_user_prompt(
        issue,
        ws,
        branch_hint,
        settings.git_branch,
        settings.issue_label,
        src.owner,
        src.repo,
    )

    logger.info(
        "Invoking Llama Stack (model=%s) for issue #%s on %s/%s (key %s)",
        model_id,
        issue.number,
        src.owner,
        src.repo,
        issue_key,
    )
    try:
        llm_summary = run_tool_assisted_fix(
            client=client,
            model_id=model_id,
            tool_group_ids=settings.tool_group_id_list,
            repo_root=ws,
            system_prompt=build_system_prompt(src.owner, src.repo, settings.git_branch),
            user_prompt=user_prompt,
            max_iterations=settings.max_llm_iterations,
            github_owner=src.owner,
            github_repo=src.repo,
            max_tool_output_chars=settings.max_tool_output_chars,
            max_chat_history_chars=settings.max_chat_history_chars,
            max_context_retries=settings.max_context_retries,
        )
    except Exception:
        logger.exception("Llama Stack run failed for issue #%s", issue.number)
        state.mark_issue_processed(
            issue_key,
            {
                "reason": "llm_failed",
                "issue": issue.number,
                "title": issue.title,
            },
        )
        return None

    logger.info("Model finished with summary (excerpt): %s", llm_summary[:2000])

    pr_url: str | None = _extract_pr_url(llm_summary)
    pr_via = "github_mcp"
    base_branch = (src.default_branch_hint or "").strip() or "main"
    pr_title = f"fix(#{issue.number}): {issue.title}"[:250]
    pr_body = (
        f"Automated change from **Developer** (GitHub issue agent).\n\n"
        f"Addresses #{issue.number}: [{issue.title}]({issue.html_url})\n\n"
        f"### Implementation summary\n\n{llm_summary}\n"
    )

    if settings.dry_run_no_pr:
        logger.info("DEVELOPER_DRY_RUN_NO_PR set; skipping MCP pull request fallback")
        pr_via = "dry_run"
    elif not pr_url and settings.mcp_create_pull_request_tool.strip():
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
                base=base_branch,
            )
            pr_via = "github_mcp_post_loop"
        except Exception:
            logger.exception(
                "MCP create pull request fallback failed for %s/%s (branch may not exist on remote)",
                src.owner,
                src.repo,
            )
    elif not pr_url:
        logger.info(
            "No pull request URL in model summary; publish may have failed or used a non-standard link"
        )

    logger.info("Pull request result: %s", pr_url or "(none; see MCP / model summary)")
    state.mark_issue_processed(
        issue_key,
        {
            "issue": issue.number,
            "title": issue.title,
            "repository": f"{src.owner}/{src.repo}",
            "pull_request": pr_url,
            "pr_via": pr_via,
        },
    )
    _maybe_notify_review(settings, pr_url)
    return pr_url


def _run_poll_loop(
    settings: Settings,
    state: StateStore,
    client: LlamaStackClient,
    model_id: str,
    src: GitSource,
) -> None:
    while True:
        try:
            issues = list_open_labeled_issues_via_mcp(
                client,
                settings,
                model_id,
                src.owner,
                src.repo,
                settings.issue_label,
            )
            pending = [
                i
                for i in issues
                if not state.is_issue_processed(_issue_workspace_key(i))
                and _issue_matches_repo(i, src.owner, src.repo)
            ]
            skipped = [
                i
                for i in issues
                if not state.is_issue_processed(_issue_workspace_key(i))
                and not _issue_matches_repo(i, src.owner, src.repo)
            ]
            for issue in skipped:
                logger.warning(
                    "Skipping issue #%s: repository does not match configured %s/%s (url=%s)",
                    issue.number,
                    src.owner,
                    src.repo,
                    issue.html_url,
                )
            if pending:
                logger.info(
                    "Poll: %s open issue(s) with label %r on %s/%s (%s already processed); "
                    "%s pending",
                    len(issues),
                    settings.issue_label,
                    src.owner,
                    src.repo,
                    len(issues) - len(pending),
                    len(pending),
                )
            else:
                logger.info(
                    "Poll: no pending work — %s open issue(s) with label %r on %s/%s%s; "
                    "sleeping %ss",
                    len(issues),
                    settings.issue_label,
                    src.owner,
                    src.repo,
                    " (all already processed)" if issues else "",
                    settings.poll_interval_seconds,
                )

            for issue in pending:
                issue_key = _issue_workspace_key(issue)

                logger.info(
                    "Processing issue #%s: %s",
                    issue.number,
                    issue.title[:120],
                )
                with trace_span(
                    "developer.process_issue",
                    span_type="AGENT",
                    inputs={
                        "issue": issue.number,
                        "title": issue.title[:200],
                        "repository": f"{src.owner}/{src.repo}",
                    },
                    issue=issue.number,
                    repository=f"{src.owner}/{src.repo}",
                ) as trace:
                    pr_url = process_github_issue(
                        settings,
                        state,
                        client,
                        model_id,
                        src,
                        issue,
                        issue_key,
                    )
                    outputs: dict[str, Any] = {
                        "status": "completed",
                        "issue": issue.number,
                    }
                    if pr_url:
                        outputs["pull_request"] = pr_url
                    trace.set_outputs(outputs)
        except Exception as exc:
            if type(exc).__name__ == "InternalServerError":
                logger.exception(
                    "Poll iteration failed (Llama Stack /v1/responses returned 500 — "
                    "often stale VLLM_URL on the llamastack pod; restart with "
                    "'oc rollout restart deployment/llamastack -n agentic-software-factory')"
                )
            else:
                logger.exception("Poll iteration failed")

        time.sleep(settings.poll_interval_seconds)


def _run_handoff_loop(
    settings: Settings,
    state: StateStore,
    client: LlamaStackClient,
    model_id: str,
    src: GitSource,
) -> None:
    work_queue = HandoffQueue()
    start_handoff_server(settings.handoff_listen_host, settings.handoff_port, work_queue)
    logger.info(
        "Event handoff enabled: work polling disabled; waiting for POSTs on %s:%s/handoff "
        "(will notify Review at %s after PRs)",
        settings.handoff_listen_host,
        settings.handoff_port,
        settings.review_handoff_url,
    )

    while True:
        work = work_queue.get()
        if work.kind != "issue":
            logger.warning(
                "Ignoring handoff kind=%r number=%s (Developer expects kind=issue)",
                work.kind,
                work.number,
            )
            continue

        issue_key = str(work.number)
        if state.is_issue_processed(issue_key):
            logger.info("Handoff issue #%s already processed; skipping", work.number)
            continue

        try:
            with trace_span(
                "developer.process_issue",
                span_type="AGENT",
                inputs={
                    "issue": work.number,
                    "repository": f"{src.owner}/{src.repo}",
                    "handoff": True,
                },
                issue=work.number,
                repository=f"{src.owner}/{src.repo}",
            ) as trace:
                issue = get_issue_via_mcp(
                    client,
                    settings,
                    model_id,
                    src.owner,
                    src.repo,
                    work.number,
                )
                if not _issue_matches_repo(issue, src.owner, src.repo):
                    logger.warning(
                        "Handoff issue #%s repository does not match configured %s/%s (url=%s)",
                        issue.number,
                        src.owner,
                        src.repo,
                        issue.html_url,
                    )
                    trace.set_outputs(
                        {
                            "status": "skipped",
                            "issue": work.number,
                            "reason": "repo_mismatch",
                        }
                    )
                else:
                    logger.info(
                        "Handoff: processing issue #%s: %s",
                        issue.number,
                        issue.title[:120],
                    )
                    pr_url = process_github_issue(
                        settings,
                        state,
                        client,
                        model_id,
                        src,
                        issue,
                        issue_key,
                    )
                    outputs: dict[str, Any] = {
                        "status": "completed",
                        "issue": issue.number,
                    }
                    if pr_url:
                        outputs["pull_request"] = pr_url
                    trace.set_outputs(outputs)
        except Exception as exc:
            if type(exc).__name__ == "InternalServerError":
                logger.exception(
                    "Handoff processing failed for issue #%s (Llama Stack /v1/responses "
                    "returned 500 — often stale VLLM_URL on the llamastack pod; restart with "
                    "'oc rollout restart deployment/llamastack -n agentic-software-factory')",
                    work.number,
                )
            else:
                logger.exception("Handoff processing failed for issue #%s", work.number)


def run_forever(settings: Settings, state: StateStore) -> None:
    src = git_source_from_clone_url(settings.git_clone_url, settings.git_branch)
    if not src:
        raise RuntimeError(
            "Could not derive GitHub owner/repo from DEVELOPER_GIT_CLONE_URL; check the URL format."
        )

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

    if settings.event_handoff:
        _run_handoff_loop(settings, state, client, model_id, src)
    else:
        _run_poll_loop(settings, state, client, model_id, src)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    settings = Settings()
    init_mlflow("developer-agent")
    if settings.github_token:
        logger.warning(
            "GITHUB_TOKEN is set but ignored: Developer has no direct GitHub network access; "
            "use GitHub MCP via Llama Stack only"
        )
    if settings.event_handoff:
        logger.info(
            "FACTORY_EVENT_HANDOFF=true: work polling disabled; HTTP handoff on port %s",
            settings.handoff_port,
        )
    state = StateStore(settings.state_file_path)
    run_forever(settings, state)


if __name__ == "__main__":
    main()
