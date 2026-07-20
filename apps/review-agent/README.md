# Review agent

**Review** polls open pull requests targeting a configured base branch, compares each PR to its linked GitHub issue via the **AI gateway**, and merges when the model decides the change addresses the spec.

The agent has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`). Listing PRs, reading issues/diffs, the assessment loop, and merge use the **Responses API** (`POST /v1/responses`) with GitHub MCP tools executed server-side by the gateway.

## Flow

1. Every **`REVIEW_POLL_INTERVAL_SECONDS`**, list open PRs targeting **`REVIEW_GIT_BRANCH`** via MCP `list_pull_requests`.
2. Skip drafts, PRs with terminal outcomes for the same head SHA, and clearly unmergeable PRs.
3. Resolve linked issues (`Fixes #N`, etc.); fall back to PR title/body if issues cannot be loaded.
4. Fetch PR file patches via MCP; prepare an **empty workspace** (no git clone).
5. Run a **Responses API** review loop (read-only MCP + optional workspace tools) → JSON `{"addresses_spec": bool, "reason": "..."}`.
6. If true: merge via MCP `merge_pull_request` (unless **`REVIEW_DRY_RUN_NO_MERGE`**).

## Prerequisites

- **Llama Stack** gateway with GitHub MCP connector.
- `REVIEW_GIT_CLONE_URL` / `REVIEW_GIT_BRANCH` (or shared `FACTORY_GIT_*`) matching the target repo and PR base.

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `REVIEW_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). On OpenShift, prefer shared `factory-agent-config`. |
| `REVIEW_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | Base branch open PRs must target. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (sole external network dependency). |
| `REVIEW_TOOL_GROUP_IDS` | **Yes** | — | GitHub MCP connector aliases. |
| `REVIEW_MERGE_METHOD` | No | `merge` | `merge` \| `squash` \| `rebase`. |
| `REVIEW_DRY_RUN_NO_MERGE` | No | `false` | Record would-merge without calling merge MCP. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

## Layout

| Path | Role |
|------|------|
| `src/review_agent/main.py` | Poll loop, orchestration |
| `src/review_agent/mcp_github.py` | PR/issue/merge via Responses API |
| `src/review_agent/llama_tools.py` | Responses API review loop |
| `src/review_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
| `src/review_agent/issue_refs.py` | Linked issue extraction |
| `src/review_agent/state_store.py` | Per-PR / head-SHA outcomes |
