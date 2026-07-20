# Developer (developer-agent)

**Developer** is a Python service that **polls for GitHub issues** on the repository configured in its **ConfigMap** (or environment), filtered by a **label** and **interval**. The agent has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`). Listing issues, coding, and publishing use the **Responses API** (`POST /v1/responses`) with GitHub MCP tools executed server-side by the gateway.

The model implements tasks in a **local workspace** (staging directory) and uses **GitHub MCP** to read remote files and publish branches/PRs.

## Flow

1. Every **`DEVELOPER_POLL_INTERVAL_SECONDS`**, uses **`POST /v1/responses`** with MCP tool **`DEVELOPER_MCP_LIST_ISSUES_TOOL`** (default `list_issues`).
2. **Skips** issues already in **`DEVELOPER_STATE_FILE`** under `processed_issues`.
3. Prepares an **empty workspace** per issue; **`DEVELOPER_GIT_CLONE_URL`** or shared **`FACTORY_GIT_CLONE_URL`** is used only to resolve `owner/repo`.
4. Runs a **Llama Stack Responses API** coding loop (GitHub MCP server-side + local workspace tools).
5. Extracts a PR URL from the model summary when present; optional **Responses API** fallback via **`DEVELOPER_MCP_CREATE_PULL_REQUEST_TOOL`** if none.

## Prerequisites

- **Llama Stack** at **`LLAMA_STACK_BASE_URL`**, with GitHub MCP connector (same tool group IDs as **`DEVELOPER_TOOL_GROUP_IDS`**).

## MCP tool names and kwargs

Defaults assume common parameter names (`owner`, `repo`, `state`, `labels` for listing). For create PR: `owner`, `repo`, `title`, `body`, `head`, `base`. Override with **`DEVELOPER_MCP_*_EXTRA_JSON`** env vars.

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

## Configuration (environment / ConfigMap)

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `DEVELOPER_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). On OpenShift, prefer shared `factory-agent-config`. |
| `DEVELOPER_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | Target branch / **PR base**. |
| `DEVELOPER_ISSUE_LABEL` | **Yes** | — | Label filter for list-issues MCP. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Llama Stack HTTP base URL (sole external dependency). |
| `DEVELOPER_TOOL_GROUP_IDS` | **Yes** | — | Comma-separated GitHub MCP connector aliases. |
| `DEVELOPER_MCP_LIST_ISSUES_TOOL` | No | `list_issues` | MCP tool for listing issues. |
| `DEVELOPER_MCP_CREATE_PULL_REQUEST_TOOL` | No | `create_pull_request` | Fallback PR create when summary has no URL; empty = skip. |
| `DEVELOPER_POLL_INTERVAL_SECONDS` | No | `120` | Poll interval. |
| `DEVELOPER_WORKSPACE_ROOT` | No | `/tmp/developer-workspaces` | Per-issue workspace parent. |
| `DEVELOPER_DRY_RUN_NO_PR` | No | `false` | Skip PR fallback. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

## Layout

| Path | Role |
|------|------|
| `src/developer_agent/main.py` | Poll loop, orchestration |
| `src/developer_agent/mcp_github.py` | Responses API for issues + PR |
| `src/developer_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
| `src/developer_agent/llama_tools.py` | Responses API coding loop |
