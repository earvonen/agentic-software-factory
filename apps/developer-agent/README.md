# Developer (developer-agent)

**Developer** is a Python service that implements labeled GitHub issues for the repository configured in its **ConfigMap** (or environment). The agent has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`) and, when event handoff is enabled, a small in-cluster HTTP peer endpoint.

By default it **polls** for open issues. When **`FACTORY_EVENT_HANDOFF=true`**, polling is **disabled** (no token-burning `list_issues` calls); the agent waits for `POST /handoff` with `{"kind":"issue","number":N}` (from Scribe once that side is wired), fetches that issue via MCP `issue_read`, implements it, then best-effort notifies Review at **`REVIEW_HANDOFF_URL`**.

## Flow (poll mode — default)

1. Every **`DEVELOPER_POLL_INTERVAL_SECONDS`**, uses **`POST /v1/responses`** with MCP tool **`DEVELOPER_MCP_LIST_ISSUES_TOOL`** (default `list_issues`).
2. **Skips** issues already in **`DEVELOPER_STATE_FILE`** under `processed_issues`.
3. Prepares an **empty workspace** per issue; **`DEVELOPER_GIT_CLONE_URL`** or shared **`FACTORY_GIT_CLONE_URL`** is used only to resolve `owner/repo`.
4. Runs a **Llama Stack Responses API** coding loop (GitHub MCP server-side + local workspace tools).
5. Extracts a PR URL from the model summary when present; optional **Responses API** fallback via **`DEVELOPER_MCP_CREATE_PULL_REQUEST_TOOL`** if none.

## Flow (event handoff mode)

1. Listens on **`FACTORY_HANDOFF_PORT`** (default `8090`) for `POST /handoff`.
2. On `{"kind":"issue","number":N}`, loads the issue via **`DEVELOPER_MCP_ISSUE_READ_TOOL`** (default `issue_read`) — no list poll.
3. Same coding / PR path as poll mode.
4. After a PR URL is known, POSTs `{"kind":"pull","number":M}` to **`REVIEW_HANDOFF_URL`** (best-effort; does not fail the issue run).

With handoff on, issues opened outside this notify path are **not** discovered until handoff is turned off or someone POSTs a handoff.

## Prerequisites

- **Llama Stack** at **`LLAMA_STACK_BASE_URL`**, with GitHub MCP connector (same tool group IDs as **`DEVELOPER_TOOL_GROUP_IDS`**).

## MCP tool names and kwargs

Defaults assume common parameter names (`owner`, `repo`, `state`, `labels` for listing). For create PR: `owner`, `repo`, `title`, `body`, `head`, `base`. For issue read: `method=get`, `owner`, `repo`, `issue_number`. Override with **`DEVELOPER_MCP_*_EXTRA_JSON`** env vars.

## Run locally

```bash
cd apps/developer-agent
pip install -e .

export DEVELOPER_GIT_CLONE_URL=https://github.com/org/application.git
export DEVELOPER_GIT_BRANCH=main
export DEVELOPER_ISSUE_LABEL=developer-task
export DEVELOPER_POLL_INTERVAL_SECONDS=120
export LLAMA_STACK_BASE_URL=http://localhost:8321
export DEVELOPER_TOOL_GROUP_IDS=mcp-github

developer-agent
```

Event handoff locally:

```bash
export FACTORY_EVENT_HANDOFF=true
export REVIEW_HANDOFF_URL=http://127.0.0.1:8091/handoff   # Review listener when available
developer-agent
# then: curl -X POST http://127.0.0.1:8090/handoff -H 'Content-Type: application/json' \
#   -d '{"kind":"issue","number":123}'
```

## Configuration (environment / ConfigMap)

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `DEVELOPER_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). On OpenShift, prefer shared `factory-agent-config`. |
| `DEVELOPER_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | Target branch / **PR base**. |
| `DEVELOPER_ISSUE_LABEL` | **Yes** | — | Label filter for list-issues MCP (poll mode). |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Llama Stack HTTP base URL (sole external dependency for GitHub). |
| `DEVELOPER_TOOL_GROUP_IDS` | **Yes** | — | Comma-separated GitHub MCP connector aliases. |
| `FACTORY_EVENT_HANDOFF` | No | `false` | When `true`, disable work polling; listen for HTTP handoff. |
| `FACTORY_HANDOFF_PORT` / `DEVELOPER_HANDOFF_PORT` | No | `8090` | Handoff HTTP listen port. |
| `REVIEW_HANDOFF_URL` | No | `http://review-agent:8090/handoff` | Notify Review after PR create (handoff mode). |
| `DEVELOPER_MCP_LIST_ISSUES_TOOL` | No | `list_issues` | MCP tool for listing issues (poll mode). |
| `DEVELOPER_MCP_ISSUE_READ_TOOL` | No | `issue_read` | MCP tool for single-issue fetch (handoff mode). |
| `DEVELOPER_MCP_CREATE_PULL_REQUEST_TOOL` | No | `create_pull_request` | Fallback PR create when summary has no URL; empty = skip. |
| `DEVELOPER_POLL_INTERVAL_SECONDS` | No | `120` | Poll interval (poll mode only). |
| `DEVELOPER_WORKSPACE_ROOT` | No | `/tmp/developer-workspaces` | Per-issue workspace parent. |
| `DEVELOPER_DRY_RUN_NO_PR` | No | `false` | Skip PR fallback. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

## Layout

| Path | Role |
|------|------|
| `src/developer_agent/main.py` | Poll or handoff loop, orchestration |
| `src/developer_agent/handoff_server.py` | In-cluster HTTP receive queue |
| `src/developer_agent/handoff_client.py` | Best-effort POST to Review |
| `src/developer_agent/mcp_github.py` | Responses API for issues + PR |
| `src/developer_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
| `src/developer_agent/llama_tools.py` | Responses API coding loop |
