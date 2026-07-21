# Known gaps

Tracked architecture and quickstart items to resolve before publication. Revisit after each monorepo change.

## Developer agent — gateway compliance

The Developer agent (`apps/developer-agent/`) reaches GitHub only through the Llama Stack AI gateway (`apps/llama-stack-kube-github/`). Workspace directories are local staging only (no git clone/push).

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**Git clone reads GitHub directly**~~ | ~~`git_repo.clone_repository()`~~ | **Fixed:** empty workspace; repo context via GitHub MCP |
| ~~**Git push writes GitHub directly**~~ | ~~`commit_branch_and_push()`~~ | **Fixed:** publish via GitHub MCP in Responses loop |
| ~~**MCP tool calls bypass Llama Stack on 0.7.x**~~ | ~~Developer chat loop~~ | **Fixed:** Responses API |
| ~~**Poll bypasses Llama Stack**~~ | ~~Developer poll~~ | **Fixed:** Responses API |
| ~~**Single-shot GitHub MCP bypasses stack**~~ | ~~PR create~~ | **Fixed:** Responses API |

**Audit date:** 2026-07-17  
**Target stack:** Llama Stack 0.7.x on OpenShift AI 3.4

## Scribe agent — gateway compliance

Scribe (`apps/scribe-agent/`) reads the shared PVC at `/app/specs` (correct factory pattern). All GitHub access goes through Llama Stack Responses API.

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**Git clone reads GitHub directly**~~ | ~~`git_repo.clone_repository()`~~ | **Fixed:** empty workspace; repo context via GitHub MCP |
| ~~**Research loop may create issues itself**~~ | ~~Model calls `issue_write` during research~~ | **Fixed:** `issue_write` / `create_issue` excluded from research `allowed_tools` |
| ~~**Issue create via direct MCP POST**~~ | ~~`create_issue_via_mcp`~~ | **Fixed:** Responses API |
| ~~**Chat loop uses client-side MCP**~~ | ~~research loop~~ | **Fixed:** Responses API |
| ~~**Issue bodies invent wrong code**~~ | Research model hallucinates APIs (e.g. issue #133) | **Fixed:** require + verify `evidence` snippets against `SCRIBE_GIT_BRANCH` via MCP before create. Gateway `github-mcp` flatten sidecar rewrites MCP `resource` file bodies to `type=text` so Llama Stack forwards real contents (validated: issue [#135](https://github.com/earvonen/redhat-screensaver/issues/135)). |

## Review agent — gateway compliance

Review (`apps/review-agent/`) polls open PRs, compares them to linked issues, and merges via Llama Stack Responses API. No git clone; empty workspace staging only.

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**Git clone of PR head**~~ | ~~standalone review-agent `clone_repository`~~ | **Fixed:** empty workspace; diffs via GitHub MCP |
| ~~**Chat Completions + client-side invoke_tool**~~ | ~~standalone review-agent~~ | **Fixed:** Responses API (poll, read, review loop, merge) |

## Fixer agent — gateway compliance

Fixer (`apps/fixer-agent/`) polls failed Tekton `PipelineRun`s and opens fix PRs entirely through the
Llama Stack Responses API. No git clone, no `kubernetes` Python client, no GitPython; empty workspace
staging only. Kubernetes MCP returns **kubectl tables** for `resources_list` and **YAML** for
`resources_get` — Fixer parses those formats (and hydrates list hits via `resources_get`) before
filtering.

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**`kubernetes` client lists PipelineRuns/TaskRuns/pods directly**~~ | ~~standalone fixer-agent `k8s_tekton.load_kube_config` / `CustomObjectsApi`~~ | **Fixed:** `mcp_kubernetes.py` — `resources_list` / `resources_get` / `pods_log` via the openshift MCP connector (Responses API) |
| ~~**GitPython clones and pushes directly**~~ | ~~standalone fixer-agent `git_repo.clone_repository` / `create_branch_commit_push_pr`~~ | **Fixed:** empty workspace; research + branch/push/PR via GitHub MCP in the Responses loop |
| ~~**GitHub REST PR fallback with raw `GITHUB_TOKEN`**~~ | ~~standalone fixer-agent `git_repo.create_branch_commit_push_pr`~~ | **Fixed:** `mcp_github.create_pull_request_via_mcp` (Responses API); `GITHUB_TOKEN` ignored (warns if set) |
| ~~**Chat Completions + client-side `tool_runtime.invoke_tool`**~~ | ~~standalone fixer-agent `llama_tools.run_tool_assisted_fix`~~ | **Fixed:** Responses API loop with both GitHub MCP and openshift MCP connectors attached |
| ~~**PyYAML for PipelineRun/TaskRun serialization**~~ | ~~standalone fixer-agent `k8s_tekton` (`yaml.safe_dump`)~~ | **Fixed:** prompt embedding uses `json.dumps`; **PyYAML** is used only to parse MCP `resources_get` YAML |
| ~~**MCP `resources_list` assumed JSON objects**~~ | `mcp_kubernetes.list_failed_pipelineruns` | **Fixed:** `k8s_text.py` parses kubectl tables; hydrate full objects with `resources_get` |
| ~~**`pods_log` crashed on multi-container Tekton Task pods**~~ | `mcp_kubernetes._pod_logs` / `build_incident_context_via_mcp` | **Fixed:** pass TaskRun `status.steps[].container` (prefer non-zero exit); soft-fail log errors |

**Assumption:** default `FIXER_PIPELINE_NAME` in `deploy/openshift.yaml` is `redhat-screensaver-build`
(the sample screensaver's Tekton `Pipeline`); override via `FIXER_PIPELINE_NAME` / `deploy/.env` for
other workloads.

## Rummager agent — gateway compliance

Rummager (`apps/rummager-agent/`) polls labeled application pods for error-like logs and **files a
GitHub issue** with root-cause analysis (not a PR) entirely through the Llama Stack Responses API.
No git clone, no `kubernetes` Python client; empty workspace staging only. Pod lists and logs use
Kubernetes MCP (`pods_list_in_namespace` / `resources_list` / `resources_get` / `pods_log`), with
kubectl-table + YAML parsing and per-container `pods_log` (same lessons as Fixer).

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**`kubernetes` client lists pods / reads logs directly**~~ | ~~standalone rummager-agent `k8s_pods.py`~~ | **Fixed:** `mcp_kubernetes.py` via openshift MCP (Responses API) |
| ~~**GitPython clones directly**~~ | ~~standalone rummager-agent `git_repo.clone_repository`~~ | **Fixed:** empty workspace; GitHub MCP only |
| ~~**Chat Completions + client-side `tool_runtime.invoke_tool`**~~ | ~~standalone rummager-agent `llama_tools.py`~~ | **Fixed:** Responses API loop with GitHub + openshift MCP connectors |
| ~~**In-pod RBAC for `pods`/`pods/log`**~~ | ~~standalone `deploy/openshift.yaml` Role~~ | **Fixed:** removed; access via Kubernetes MCP SA |
| ~~**Opened fix PRs instead of RCA issues**~~ | ~~early factory port mirrored Fixer PR flow~~ | **Fixed:** aligned with standalone `c35315b` — issue-only prompts; block PR/code-mutation MCP tools; `create_issue_via_mcp` fallback |

**Assumption:** defaults select `app=redhat-screensaver` in `agentic-software-factory` targeting
`earvonen/redhat-screensaver` on branch `test`; override via ConfigMap / `deploy/.env`.

## Agent network isolation

Agents have **no direct GitHub client code** (no git clone/push; GitHub only via Llama Stack). Optional egress hardening lives in `deploy/agent-network-policies.yaml` (DNS 53+5353 + TCP **8321** in-namespace). **Not applied by `deploy/deploy.sh`** — apply manually when desired:

```bash
oc apply -f deploy/agent-network-policies.yaml -n agentic-software-factory
```

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**Agent pods could reach github.com**~~ | git clone / git push | **Fixed:** removed from agent code; GitHub only via gateway |
| ~~**Egress NetworkPolicy broke DNS**~~ | OpenShift CoreDNS uses pod port **5353** | **Fixed:** optional manifest allows DNS 53+5353 to `openshift-dns` |
| ~~**End-to-end validation under policy**~~ | Cluster | **Fixed (2026-07-16):** spec → Scribe issue #129 → Developer [PR #130](https://github.com/earvonen/redhat-screensaver/pull/130) with policies applied |
| ~~**Fixer agent pod not covered**~~ | ~~`deploy/agent-network-policies.yaml`~~ | **Fixed:** added `fixer-agent-egress` (same DNS + Llama Stack :8321 pattern) |
| ~~**Rummager agent pod not covered**~~ | ~~`deploy/agent-network-policies.yaml`~~ | **Fixed:** added `rummager-agent-egress` |

## AI gateway — GitHub MCP content forwarding

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**`get_file_contents` bodies dropped**~~ | GitHub MCP returns file text as MCP `resource`; Llama Stack Responses forwards only `type=text` | **Fixed:** `mcp-flatten` sidecar (`openshift/github-mcp-flatten-proxy.py`) rewrites resources → text before nginx exposes `:8080` |

## Quickstart publication checklist

See root [`README.md`](../README.md) and [rh-ai-quickstart CONTRIBUTING](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/CONTRIBUTING.md).

### Level 1 — Community (in progress → completed)

| Item | Status |
|------|--------|
| README structure (title, short desc, architecture, requirements, deploy, delete, tags) | Done |
| `LICENSE` (Apache-2.0) | Done |
| `docs/images/` (architecture + spec collector screenshot + E2E flow) | Done |
| Unified `deploy/deploy.sh` + `deploy/delete.sh` + `factory-agent-config` | Done |
| Spec collector + Scribe + Developer + Review + Fixer + Rummager | Done (gateway-only agents) |
| Sample workload | External / BYO — [sample-workload.md](sample-workload.md) |
| Spec → Scribe → Developer → Review E2E | Validated (multi-issue/PR path; e.g. issues [#144](https://github.com/earvonen/redhat-screensaver/issues/144)/[#145](https://github.com/earvonen/redhat-screensaver/issues/145)) |
| Agent NetworkPolicies | Optional (`deploy/agent-network-policies.yaml`); not applied by `deploy.sh` |
| **Org handoff (you)** | Pending — see below |

**Org handoff (outside this repo):**

1. [Request membership](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/issues/new/choose) in `rh-ai-quickstart` (or ask an owner to transfer).
2. Transfer or fork this repository into `rh-ai-quickstart/` (keep a descriptive name).
3. Set GitHub **About** to a one-sentence what/why description (can reuse the README short description).
4. Set topic `work-in-progress` while packaging; switch to `completed` when you consider Level 1 done.
5. Confirm README **Tags** industry (`Media and IT services`) and product (`Red Hat OpenShift AI`) match the CONTRIBUTING lists.

### Level 2 — Catalog (deferred backlog)

Not required for Level 1 / org listing. Track for redhat.com publication ([PUBLISHING.md](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/PUBLISHING.md)):

| Item | Status |
|------|--------|
| Arcade + video for “See it in action” | Deferred (screenshots + validation steps stand in for now) |
| Content Toolbox / trademark / WCAG polish pass | Deferred |
| Submit submodule PR to [ai-quickstart-pub](https://github.com/rh-ai-quickstart/ai-quickstart-pub) | Deferred |
| Optional: apply NetworkPolicies by default in `deploy.sh` | Deferred |
| Optional: deeper Fixer/Rummager guided validation in README | Deferred |

### Architecture status (agents)

Gateway compliance for Developer, Scribe, Review, Fixer, and Rummager is complete (Responses API + MCP only; no direct GitHub/kube clients). Historical gap tables above remain as an audit trail.
