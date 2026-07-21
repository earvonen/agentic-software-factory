# Fixer agent

**Fixer** watches a configured Tekton `Pipeline` for **failed** `PipelineRun`s, gathers root-cause context
(status, TaskRuns, pod logs), and drives a **Llama Stack** model that reads the failing repository, stages
a fix, and opens a pull request — all through the **AI gateway**.

The agent has **no direct network access to GitHub or the Kubernetes API** — only to **Llama Stack**
(`LLAMA_STACK_BASE_URL`). Listing failed `PipelineRun`s, TaskRuns, and pod logs uses the **Responses API**
(`POST /v1/responses`) with **Kubernetes MCP** (openshift connector) tools executed server-side by the
gateway. The repair loop attaches **both** the Kubernetes MCP and **GitHub MCP** connectors so the model
can research the code and publish its own pull request.

## Flow

1. Every **`FIXER_POLL_INTERVAL_SECONDS`**, list `PipelineRun`s in **`FIXER_WATCH_NAMESPACE`** via
   Kubernetes MCP `resources_list` (`tekton.dev/v1`, `PipelineRun`).
2. Keep only runs with `status.conditions[].type=Succeeded,status=False`, whose
   `spec.pipelineRef.name` matches **`FIXER_PIPELINE_NAME`** (optionally scoped by
   **`FIXER_PIPELINE_NAMESPACE`**). Time filter: after the first poll, only failures whose
   `completionTime` is after the previous poll’s start (saved cursor). On cold start (no cursor),
   use **`FIXER_MAX_COMPLETION_AGE_SECONDS`** lookback (default 120s).
3. For each match, build incident context via Kubernetes MCP: the `PipelineRun` detail
   (`resources_get`), its `TaskRun`s (`resources_list` with `labelSelector
   tekton.dev/pipelineRun=<name>`), and their pod logs (`pods_log`).
4. Resolve the GitHub repository from `spec.params` (`git-url` / `git-revision`) or
   Pipelines-as-Code annotations on the `PipelineRun` (no clone — reads happen via GitHub MCP).
5. Prepare an **empty workspace** (no git clone) and run a **Responses API** repair loop with the
   GitHub MCP + Kubernetes MCP connectors and local workspace tools: the model reads the repo via
   GitHub MCP, stages edits with `workspace_write_file` if useful, then **publishes the fix itself**
   via GitHub MCP (branch, push, pull request).
6. If the model's summary has no PR link, Fixer falls back to opening the pull request via GitHub MCP
   `create_pull_request` directly (unless **`FIXER_DRY_RUN_NO_PR`**, which skips publishing entirely).
7. Record the outcome in the state file, keyed by `PipelineRun` UID, so the same failure is not
   re-processed.

## Prerequisites

- **Llama Stack** gateway with **GitHub MCP** and **Kubernetes/OpenShift MCP** connectors registered.
- **Tekton Pipelines** running in the watched namespace, with `PipelineRun`s carrying `git-url` /
  `git-revision` params (or Pipelines-as-Code annotations) so Fixer can resolve the target repo.

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `FIXER_WATCH_NAMESPACE` / `FACTORY_WATCH_NAMESPACE` | **Yes** | — | Namespace to list `PipelineRun`s from (via Kubernetes MCP). On OpenShift, prefer shared `factory-agent-config`. |
| `FIXER_PIPELINE_NAME` | **Yes** | — | Only process runs whose `spec.pipelineRef.name` matches. |
| `FIXER_PIPELINE_NAMESPACE` | No | — | If set, the resolved Pipeline namespace must also match. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL (sole external network dependency). |
| `FIXER_TOOL_GROUP_IDS` | **Yes** | — | GitHub + OpenShift MCP connector aliases (e.g. `mcp-github,mcp-openshift`). |
| `FIXER_POLL_INTERVAL_SECONDS` | No | `120` | Sleep between poll loops. |
| `FIXER_MAX_COMPLETION_AGE_SECONDS` | No | `120` | Cold-start lookback only (no saved cursor yet). Later polls use a cursor from the previous poll start through now. Empty disables time filtering on cold start. |
| `FIXER_STATE_FILE` | No | `/tmp/fixer-agent-state.json` | JSON file of processed PipelineRun UIDs. |
| `FIXER_WORKSPACE_ROOT` | No | `/tmp/fixer-workspaces` | Parent directory for empty per-run staging directories. |
| `FIXER_MAX_LLM_ITERATIONS` | No | `40` | Max Responses API tool-loop turns. |
| `FIXER_LOG_TRUNCATE_BYTES` | No | `65536` | Approximate cap for collected pod logs. |
| `FIXER_PR_YAML_MAX_BYTES` | No | `131072` | Max size of the embedded PipelineRun JSON in the prompt. |
| `FIXER_PR_BRANCH_PREFIX` | No | `fixer-agent` | Suggested branch prefix for the model / PR fallback. |
| `FIXER_DRY_RUN_NO_PR` | No | `false` | If `true`, block publishing MCP tools and skip the PR fallback. |
| `FIXER_MCP_RESOURCES_LIST_TOOL` / `..._GET_TOOL` / `FIXER_MCP_PODS_LIST_IN_NAMESPACE_TOOL` / `FIXER_MCP_PODS_LOG_TOOL` | No | see `config.py` | Kubernetes MCP tool name overrides. |
| `FIXER_MCP_TOOL_CREATE_PULL_REQUEST` | No | `create_pull_request` | GitHub MCP tool name for the post-loop PR fallback. |
| `GITHUB_TOKEN` | No | — | **Ignored** (no direct GitHub network access from this agent). |

## Layout

| Path | Role |
|------|------|
| `src/fixer_agent/main.py` | Poll loop, incident-context prompt, orchestration |
| `src/fixer_agent/mcp_kubernetes.py` | Failed-PipelineRun listing + incident context via Kubernetes MCP |
| `src/fixer_agent/mcp_github.py` | Post-loop pull-request fallback via GitHub MCP |
| `src/fixer_agent/llama_tools.py` | Responses API repair loop (GitHub MCP + Kubernetes MCP + workspace tools) |
| `src/fixer_agent/git_repo.py` | PipelineRun → `GitSource` (owner/repo/base branch; discovery only, no clone) |
| `src/fixer_agent/state_store.py` | Per-PipelineRun-UID processed state |
