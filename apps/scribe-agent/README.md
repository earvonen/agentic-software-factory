# Scribe agent

**Scribe** reads plain-text requirement files from the **shared PVC** (`factory-requirements`, mount `/app/specs`) written by **spec collector**, decomposes them into GitHub issues via the **AI gateway**, and labels agent-assigned work for the **Developer** agent.

Scribe is the **only** factory agent with direct filesystem access to the shared volume. It has **no direct network access to GitHub** — only to **Llama Stack** (`LLAMA_STACK_BASE_URL`) and, when event handoff is enabled, a best-effort HTTP notify to Developer.

## Flow

1. **Spec collector** saves `spec-<timestamp>.txt` under `/app/specs`.
2. Scribe polls `/app/specs` every `SCRIBE_POLL_INTERVAL_SECONDS` (deduped by SHA-256).
3. For each new file: **Llama Stack Responses API** research loop (GitHub MCP server-side + workspace tools) → JSON issue plan with `evidence` for agent-assigned work.
4. **Evidence verification:** re-fetch cited files on `SCRIBE_GIT_BRANCH` via MCP `get_file_contents`; drop / one retry if snippets are missing.
5. Creates remaining issues via **Responses API** + GitHub MCP (`issue_write` by default); appends verified evidence to the issue body.
6. When **`FACTORY_EVENT_HANDOFF=true`**, after each **agent-labeled** issue is created, POSTs `{"kind":"issue","number":N}` to **`DEVELOPER_HANDOFF_URL`** (best-effort; create still succeeds if notify fails).

## Prerequisites

- **Llama Stack** gateway with GitHub MCP connector.
- **Shared PVC** `factory-requirements` at `/app/specs`.
- `SCRIBE_GIT_CLONE_URL` / `SCRIBE_GIT_BRANCH` (or shared `FACTORY_GIT_*`) to identify target repo.

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `SCRIBE_WATCH_DIRECTORY` | **Yes** | — | Directory to scan (`/app/specs` on cluster). |
| `SCRIBE_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL` | **Yes** | — | URL to derive `owner/repo` (not fetched by the agent). On OpenShift, prefer shared `factory-agent-config`. |
| `SCRIBE_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | Default branch for GitHub MCP context. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (sole external network dependency for GitHub). |
| `SCRIBE_TOOL_GROUP_IDS` | **Yes** | — | GitHub MCP connector aliases. |
| `SCRIBE_AGENT_IMPLEMENTATION_LABEL` | No | `agent` | Label for Developer-assigned work. |
| `FACTORY_EVENT_HANDOFF` | No | `false` | When `true`, notify Developer after agent-labeled issue create. |
| `DEVELOPER_HANDOFF_URL` | No | `http://developer-agent:8090/handoff` | Developer handoff POST URL. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub from agent). |

Research loop MCP `allowed_tools` excludes `issue_write` / `create_issue` so issue creation runs only in the controlled post-loop path (labels, dry-run).

Agent-assigned issues must include `evidence` (`path` + verbatim `snippet`). Scribe re-fetches those files on `SCRIBE_GIT_BRANCH` via MCP and drops / retries plans whose snippets do not appear in the real tree. Verified evidence is appended to the GitHub issue body. File reads require the gateway **GitHub MCP flatten** sidecar (see `apps/llama-stack-kube-github`); without it, MCP returns only a download-status line and verification fails.

| Path | Role |
|------|------|
| `src/scribe_agent/main.py` | Poll loop, orchestration |
| `src/scribe_agent/handoff_client.py` | Best-effort POST to Developer |
| `src/scribe_agent/mcp_github.py` | Issue create + `get_file_contents` evidence fetch via Responses API |
| `src/scribe_agent/llama_tools.py` | Responses API research loop |
| `src/scribe_agent/git_repo.py` | Clone URL → `GitSource` (owner/repo only) |
