# Rummager agent

**Rummager** watches labeled application pods for **error-like** log lines, performs root-cause
analysis via the **Kubernetes MCP** + **GitHub MCP**, and **files a GitHub issue** (not a PR).
All cluster and GitHub access goes through the Llama Stack AI gateway (`LLAMA_STACK_BASE_URL`).
There is **no** Kubernetes Python client and **no** git clone — only an empty staging workspace.

## Flow

1. Every **`RUMMAGER_POLL_INTERVAL_SECONDS`**, list Pods in **`RUMMAGER_KUBERNETES_NAMESPACE`** matching
   **`RUMMAGER_POD_LABEL_NAME`=`RUMMAGER_POD_LABEL_VALUE`** via Kubernetes MCP
   (`pods_list_in_namespace` / `resources_list`; kubectl tables are parsed). Tekton Task pods that
   share the app label are skipped.
2. For each pod, `resources_get` for container names, then `pods_log` per container.
3. If logs match **`RUMMAGER_ERROR_LOG_SUBSTRINGS`** and/or **`RUMMAGER_ERROR_LOG_REGEX`**, fingerprint
   the incident and skip if already in the state file.
4. Run a **Responses API** RCA loop (GitHub MCP read/search + `issue_write`/`create_issue`; code-mutation
   / PR tools blocked) with openshift MCP for optional cluster context.
5. Record outcome in the state file so the same log fingerprint is not reprocessed.

## Prerequisites

- Llama Stack with **mcp-github** and **mcp-openshift** connectors.
- Target app pods labeled as configured (sample: `app=redhat-screensaver` in `agentic-software-factory`).
- `RUMMAGER_GIT_REPOSITORY` (`owner/repo`) or `FACTORY_GIT_CLONE_URL`, plus `RUMMAGER_GIT_BRANCH` / `FACTORY_GIT_BRANCH` for MCP code refs.

## Configuration

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `RUMMAGER_KUBERNETES_NAMESPACE` / `RUMMAGER_WATCH_NAMESPACE` / `FACTORY_WATCH_NAMESPACE` | **Yes** | — | Namespace to list pods from. On OpenShift, prefer shared `factory-agent-config`. |
| `RUMMAGER_POD_LABEL_NAME` | **Yes** | — | Label key (e.g. `app`). |
| `RUMMAGER_POD_LABEL_VALUE` | **Yes** | — | Label value (e.g. `redhat-screensaver`). |
| `RUMMAGER_GIT_REPOSITORY` | **Yes*** | — | `owner/repo` (*or derive from `RUMMAGER_GIT_CLONE_URL` / `FACTORY_GIT_CLONE_URL`). |
| `RUMMAGER_GIT_BRANCH` / `FACTORY_GIT_BRANCH` | **Yes** | — | GitHub MCP ref for code citation. |
| `RUMMAGER_POLL_INTERVAL_SECONDS` | No | `120` | Sleep between polls. |
| `RUMMAGER_LOG_MAX_AGE_SECONDS` | No | `120` | Preferred log window (aligned with poll; best-effort via MCP). |
| `RUMMAGER_ERROR_LOG_SUBSTRINGS` | No | `ERROR,FATAL,…` | Case-insensitive triggers. |
| `RUMMAGER_TOOL_GROUP_IDS` | **Yes** | — | e.g. `mcp-github,mcp-openshift`. |
| `LLAMA_STACK_BASE_URL` | **Yes** | — | Gateway URL. |
| `RUMMAGER_DRY_RUN_NO_PR` | No | `false` | Analyze only; do not create issues (legacy name). |

## Layout

| Path | Role |
|------|------|
| `src/rummager_agent/main.py` | Poll loop + orchestration |
| `src/rummager_agent/mcp_kubernetes.py` | Pod list + logs via Kubernetes MCP |
| `src/rummager_agent/k8s_text.py` | kubectl-table / YAML MCP parsers |
| `src/rummager_agent/log_detect.py` | Substring/regex + fingerprint excerpt |
| `src/rummager_agent/llama_tools.py` | Responses API RCA + issue loop |
| `src/rummager_agent/mcp_github.py` | Post-loop `issue_write` / `create_issue` fallback |
| `src/rummager_agent/git_repo.py` | Resolve owner/repo (no clone) |
| `src/rummager_agent/state_store.py` | Incident fingerprint dedupe |
