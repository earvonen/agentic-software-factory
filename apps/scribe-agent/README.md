# Scribe agent

**Scribe** is the factory agent that reads plain-text requirement files from the **shared PVC** (`factory-requirements`, mount `/app/specs`) written by **spec collector**, decomposes them into GitHub issues via the **AI gateway**, and labels agent-assigned work for the **Developer** agent.

Scribe is the **only** factory agent with direct filesystem access to the shared volume. All GitHub operations go through Llama Stack (`LLAMA_STACK_BASE_URL`).

## Flow

1. **Spec collector** saves `spec-<timestamp>.txt` under `/app/specs`.
2. Scribe polls `/app/specs` every `SCRIBE_POLL_INTERVAL_SECONDS` for new `*.txt` content (deduped by SHA-256 in `SCRIBE_STATE_FILE`).
3. For each new file: optional shallow **git clone** for README context, **Llama Stack** chat loop with GitHub MCP + workspace tools, JSON issue plan.
4. Creates issues via GitHub MCP (`issue_write` by default) through the gateway connector.

## Prerequisites

- **Llama Stack** gateway deployed (`apps/llama-stack-kube-github`) with GitHub MCP connector.
- **Shared PVC** `factory-requirements` mounted at `/app/specs` (applied by `deploy/deploy.sh`).
- Target repo configured in `SCRIBE_GIT_CLONE_URL` / `SCRIBE_GIT_BRANCH` (should match Developer agent target).

## Run locally

```bash
cd apps/scribe-agent
pip install -e .

export SCRIBE_WATCH_DIRECTORY=./inbox
mkdir -p inbox
export SCRIBE_GIT_CLONE_URL=https://github.com/org/application.git
export SCRIBE_GIT_BRANCH=main
export LLAMA_STACK_BASE_URL=http://localhost:8321
export SCRIBE_TOOL_GROUP_IDS=mcp-github

scribe-agent
```

Drop a `.txt` file into `inbox/` to test.

## OpenShift deploy

```bash
./deploy/deploy.sh
```

Set `BUILD_SCRIBE_AGENT=0` to skip the image build. Override repo settings via `SCRIBE_GIT_CLONE_URL` and `SCRIBE_GIT_BRANCH` in `deploy/.env` (patched by `deploy/deploy.sh`).

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `SCRIBE_WATCH_DIRECTORY` | **Yes** | — | Directory to scan (`/app/specs` on cluster). |
| `SCRIBE_GIT_CLONE_URL` | **Yes** | — | Target repo clone URL (resolves owner/repo). |
| `SCRIBE_GIT_BRANCH` | **Yes** | — | Branch for README/docs context. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (`http://llamastack-service:8321`). |
| `SCRIBE_TOOL_GROUP_IDS` | **Yes** | — | Comma-separated connector aliases (e.g. `mcp-github`). |
| `SCRIBE_AGENT_IMPLEMENTATION_LABEL` | No | `agent` | Label when source assigns work to Developer. |
| `SCRIBE_POLL_INTERVAL_SECONDS` | No | `60` | Poll interval. |
| `SCRIBE_STATE_FILE` | No | `/tmp/...` | Dedup state JSON (use PVC path on cluster). |
| `SCRIBE_DRY_RUN_NO_ISSUES` | No | `false` | Log planned issues without creating. |
| `GITHUB_TOKEN` | No | — | HTTPS git clone only (known gap: not via gateway). |

## Factory integration

| Component | Integration |
|-----------|-------------|
| **Spec collector** | Writes `spec-*.txt` to same PVC |
| **Developer agent** | Picks up issues with label `agent` |
| **AI gateway** | Inference + GitHub MCP for research and issue creation |

## Known gaps

- **Git clone** uses direct HTTPS to GitHub for README context (same as Developer agent).
- **Issue creation** uses connector MCP invoke (not Responses API) on Llama Stack 0.7.x — tracked in `docs/known-gaps.md`.

## Layout

| Path | Role |
|------|------|
| `src/scribe_agent/main.py` | Poll loop, orchestration |
| `src/scribe_agent/mcp_github.py` | GitHub issue creation via gateway |
| `src/scribe_agent/connector_tools.py` | Connectors API + MCP invoke (0.7.x) |
| `src/scribe_agent/llama_tools.py` | Chat loop with MCP + workspace tools |
| `src/scribe_agent/git_repo.py` | Shallow clone for context |
| `src/scribe_agent/state_store.py` | Content-hash dedup |
| `deploy/openshift.yaml` | Deployment + ConfigMap + PVC mount |
