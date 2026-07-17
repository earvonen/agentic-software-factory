# Scribe agent

**Scribe** reads plain-text requirement files from the **shared PVC** (`factory-requirements`, mount `/app/specs`) written by **spec collector**, decomposes them into GitHub issues via the **AI gateway**, and labels agent-assigned work for the **Developer** agent.

Scribe is the **only** factory agent with direct filesystem access to the shared volume. It has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`).

## Flow

1. **Spec collector** saves `spec-<timestamp>.txt` under `/app/specs`.
2. Scribe polls `/app/specs` every `SCRIBE_POLL_INTERVAL_SECONDS` (deduped by SHA-256).
3. For each new file: **Llama Stack Responses API** research loop (GitHub MCP server-side + workspace tools) → JSON issue plan.
4. Creates issues via **Responses API** + GitHub MCP (`issue_write` by default).

## Prerequisites

- **Llama Stack** gateway with GitHub MCP connector.
- **Shared PVC** `factory-requirements` at `/app/specs`.
- `SCRIBE_GIT_CLONE_URL` / `SCRIBE_GIT_BRANCH` to identify target repo (should match Developer).

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `SCRIBE_WATCH_DIRECTORY` | **Yes** | — | Directory to scan (`/app/specs` on cluster). |
| `SCRIBE_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). |
| `SCRIBE_GIT_BRANCH` | **Yes** | — | Default branch for GitHub MCP context. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (sole external network dependency). |
| `SCRIBE_TOOL_GROUP_IDS` | **Yes** | — | GitHub MCP connector aliases. |
| `SCRIBE_AGENT_IMPLEMENTATION_LABEL` | No | `agent` | Label for Developer-assigned work. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

Research loop MCP `allowed_tools` excludes `issue_write` / `create_issue` so issue creation runs only in the controlled post-loop path (labels, dry-run).

| Path | Role |
|------|------|
| `src/scribe_agent/main.py` | Poll loop, orchestration |
| `src/scribe_agent/mcp_github.py` | Issue creation via Responses API |
| `src/scribe_agent/llama_tools.py` | Responses API research loop |
| `src/scribe_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
