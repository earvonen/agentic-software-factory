# Review agent

**Review** decides whether open pull requests adequately implement their linked GitHub issues via the **AI gateway**, and merges when the model says the change addresses the spec.

The agent has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`) and, when event handoff is enabled, a small in-cluster HTTP peer endpoint.

By default it **polls** for open PRs. When **`FACTORY_EVENT_HANDOFF=true`**, polling is **disabled** (no token-burning `list_pull_requests` calls); the agent waits for `POST /handoff` with `{"kind":"pull","number":N}` (from Developer), loads that PR via MCP, and reviews/merges as usual.

## Flow (poll mode — default)

1. Every **`REVIEW_POLL_INTERVAL_SECONDS`**, list open PRs targeting **`REVIEW_GIT_BRANCH`** via MCP `list_pull_requests`.
2. Skip drafts, PRs with terminal outcomes for the same head SHA, and clearly unmergeable PRs.
3. Resolve linked issues (`Fixes #N`, etc.); fall back to PR title/body if issues cannot be loaded.
4. Fetch PR file patches via MCP; prepare an **empty workspace** (no git clone).
5. Run a **Responses API** review loop (read-only MCP + optional workspace tools) → JSON `{"addresses_spec": bool, "reason": "..."}`.
6. If true: merge via MCP `merge_pull_request` (unless **`REVIEW_DRY_RUN_NO_MERGE`**).

## Flow (event handoff mode)

1. Listens on **`FACTORY_HANDOFF_PORT`** (default `8090`) for `POST /handoff`.
2. On `{"kind":"pull","number":N}`, loads that PR via MCP `pull_request_read` — no list poll.
3. Same review / merge path as poll mode.

With handoff on, PRs opened outside this notify path are **not** discovered until handoff is turned off or someone POSTs a handoff. If a PR is not yet mergeable, Review skips it; re-notify (or disable handoff) to retry.

## Prerequisites

- **Llama Stack** gateway with GitHub MCP connector.
- `REVIEW_GIT_CLONE_URL` / `REVIEW_GIT_BRANCH` (or shared `FACTORY_GIT_*`) matching the target repo and PR base.

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `REVIEW_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). On OpenShift, prefer shared `factory-agent-config`. |
| `REVIEW_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | Base branch open PRs must target. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (sole external network dependency for GitHub). |
| `REVIEW_TOOL_GROUP_IDS` | **Yes** | — | GitHub MCP connector aliases. |
| `FACTORY_EVENT_HANDOFF` | No | `false` | When `true`, disable work polling; listen for HTTP handoff. |
| `FACTORY_HANDOFF_PORT` / `REVIEW_HANDOFF_PORT` | No | `8090` | Handoff HTTP listen port. |
| `REVIEW_MERGE_METHOD` | No | `merge` | `merge` \| `squash` \| `rebase`. |
| `REVIEW_DRY_RUN_NO_MERGE` | No | `false` | Record would-merge without calling merge MCP. |
| `REVIEW_POLL_INTERVAL_SECONDS` | No | `60` | Poll interval (poll mode only). |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

## Layout

| Path | Role |
|------|------|
| `src/review_agent/main.py` | Poll or handoff loop, orchestration |
| `src/review_agent/handoff_server.py` | In-cluster HTTP receive queue |
| `src/review_agent/mcp_github.py` | PR/issue/merge via Responses API |
| `src/review_agent/llama_tools.py` | Responses API review loop |
| `src/review_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
| `src/review_agent/issue_refs.py` | Linked issue extraction |
| `src/review_agent/state_store.py` | Per-PR / head-SHA outcomes |
