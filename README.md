# Deploy an agentic software factory on OpenShift AI

Deploy an agentic software factory where AI agents turn notes into GitHub issues, PRs, reviews, pipeline fixes, and log triage on OpenShift AI.

## Table of Contents

- [Overview](#overview)
- [Detailed description](#detailed-description)
  - [See it in action](#see-it-in-action)
  - [Architecture diagrams](#architecture-diagrams)
- [Requirements](#requirements)
  - [Minimum hardware requirements](#minimum-hardware-requirements)
  - [Minimum software requirements](#minimum-software-requirements)
  - [Required user permissions](#required-user-permissions)
- [Deploy](#deploy)
  - [Prerequisites](#prerequisites)
  - [Installation](#installation)
  - [Validating the deployment](#validating-the-deployment)
  - [Delete](#delete)
- [Repository structure](#repository-structure)
- [References](#references)
- [Technical details](#technical-details)
- [Tags](#tags)

## Overview

Software teams lose time translating ideas into tickets, implementations, reviews, and production fixes. This AI quickstart demonstrates an **agentic software factory** on OpenShift AI: specialized agents collaborate around a GitHub-hosted application so you can watch the development lifecycle run with minimal manual handoffs. A small external sample app is optional; the factory itself is workload-agnostic.

After deploying, you can write requirements in the **spec collector** UI, let agents file and implement GitHub work, automatically review pull requests against the original spec, repair broken Tekton pipelines, and open issues when application logs show errors.

## Detailed description

Product owners and engineers often brainstorm in documents, chat, or ad hoc notes. Turning those notes into tracked work, correct implementations, and stable releases still depends on humans copying context between tools. The agentic software factory closes that gap by chaining agents that each own one step of delivery.

The **Scribe** agent is the only agent that reads cluster data from a local mount: it reads text files from the shared persistent volume written by the **spec collector**, then uses the **AI gateway** to break them into GitHub issues. The **Developer** agent watches for issues labeled for automation, implements changes in the application repository, and opens pull requests—all through the gateway. The **Review** agent compares each open pull request against the originating issue via the gateway; when the implementation matches the spec, it approves and merges. The **Fixer** agent queries Tekton pipeline status through the gateway's **Kubernetes MCP**, performs root-cause analysis, and opens fix pull requests when it can. The **Rummager** agent queries demo application logs through the same **Kubernetes MCP**, investigates error patterns, and files GitHub issues with root-cause analysis via **GitHub MCP** when it finds likely defects.

At the center sits the **AI gateway** (`apps/llama-stack-kube-github`): a **Llama Stack** deployment that abstracts **LLM inference** (via **vLLM**) and in-cluster **MCP servers** for **GitHub** and **Kubernetes/OpenShift**. Except for the Scribe agent's read of the shared PV, every agent talks only to this gateway—for model reasoning, GitHub API actions, application logs, and Tekton status—instead of holding separate credentials or direct cluster clients.

Together with an optional **sample application** on **Red Hat® OpenShift® AI**, the quickstart shows how agentic AI can accelerate delivery while keeping humans in control of GitHub and cluster boundaries.

### See it in action

![Spec collector UI: title, requirement textarea, AI pipeline input badge with verify notice, and Save specification button](docs/images/spec-collector-ui.png)

![End-to-end flow from Spec collector through Scribe, Developer, and Review to merge](docs/images/factory-e2e-flow.svg)

An interactive Arcade and short video are planned for a later catalog revision. Until then, use the screenshots above and [Validating the deployment](#validating-the-deployment) to exercise the factory on your own cluster (multi-feature notes become multiple issues and PRs; Review merges each PR that matches its linked issue).

### Architecture diagrams

![Architecture diagram showing the agentic software factory: Scribe reads a shared PV locally; all agents including Fixer and Rummager reach GitHub, Tekton, and application logs only through the central Llama Stack AI gateway and its MCP connectors](docs/images/architecture.svg)

**Data flow summary**

1. **Ideation** — The **spec collector** UI writes plain-text requirement files to a shared persistent volume.
2. **Scribe** — Reads those files from the mounted PV (the only direct filesystem access in the factory), then uses the **AI gateway** to create GitHub issues.
3. **Developer** — Uses the gateway to pick up labeled issues, implement changes, and open pull requests.
4. **Review** — Uses the gateway to validate pull requests against the original issue text and merge when the spec is satisfied.
5. **Fixer** — Uses the gateway's **Kubernetes MCP** to query failed Tekton `PipelineRun` objects, perform root-cause analysis, and open fix pull requests via **GitHub MCP**.
6. **Rummager** — Uses the gateway's **Kubernetes MCP** to query demo application logs, perform root-cause analysis, and open GitHub issues via **GitHub MCP**.
7. **AI gateway** — `apps/llama-stack-kube-github` runs **Llama Stack** as the factory's single abstraction for agents: **vLLM** chat/completions plus **MCP** tool invocation against **GitHub** and **Kubernetes/OpenShift** (including Tekton status and pod logs). External credentials and connector URLs are configured once on the gateway, not per agent.

## Requirements

### Minimum hardware requirements

Figures below are taken from the Deployments and PVCs in this repository (requests/limits as declared). They do **not** include an optional sample app (e.g. screensaver) or in-cluster **vLLM**.

**Factory namespace (AI gateway + five agents + spec collector)**

| Resource | Requests (sum) | Limits (where set) |
|----------|----------------|--------------------|
| CPU | ~1.1 vCPU (`1050m`: 5×`100m` agents + `50m` spec collector + `500m` Llama Stack) | Agents have **no** CPU limit; spec collector `500m`; Llama Stack `2` |
| Memory | ~3.4 GiB (5×`256Mi` + `128Mi` + `2Gi`) | ~18 GiB (5×`2Gi` agents + `256Mi` spec collector + `8Gi` Llama Stack) |
| Storage | — | `10Gi` PVC `factory-requirements` + `20Gi` Llama Stack distribution volume |

GitHub MCP and Kubernetes MCP Deployments in this repo do not set resource requests/limits; budget a little extra CPU/memory for those pods in practice.

**LLM inference (vLLM or other OpenAI-compatible endpoint — not deployed by this quickstart)**

Size the model server for the model you choose. A common mid-size GPU chat model often needs roughly:

- GPU: 1 NVIDIA GPU with **≥24 GiB** VRAM (for example L4, A10, or L40S class)
- Node CPU / memory: on the order of **8–16** vCPU and **32–64 GiB** (depends on ServingRuntime / model)
- Storage: enough for weights (often **tens of GiB**; check the model card)

> **Note:** If `VLLM_URL` points at an endpoint outside the factory namespace, you do not need a GPU node in `agentic-software-factory`; Llama Stack only needs network reachability to that URL.


### Minimum software requirements

Tested with:

- **Red Hat OpenShift** 4.16 or later
- **OpenShift AI** 3.4 (RHOAI self-managed)
- **Llama Stack** 0.7.x via the RHOAI-managed Llama Stack Operator (`registry.redhat.io/rhoai/odh-llama-stack-core-rhel9:v3.4`)
- **vLLM** serving an OpenAI-compatible `/v1` API reachable from namespace `agentic-software-factory`
- **Tekton Pipelines** operator (for Fixer agent pipeline monitoring)
- **GitHub** repository and personal access token for MCP GitHub tools
- Client tools: `oc` CLI 4.16+, `python3` 3.12+ (for bundled validation scripts), `git`

### Required user permissions

**One-time cluster setup (cluster administrator)**

- Install OpenShift AI and enable the Llama Stack Operator in the `DataScienceCluster`
- Ensure the cluster can pull `registry.redhat.io` images (global pull secret)
- Install Tekton Pipelines if not already present

**Day-to-day deploy and use (namespace user)**

After the platform prerequisites exist, a regular OpenShift user with permission to create and manage resources in namespace **`agentic-software-factory`** can deploy and operate the factory without cluster-admin access. That user must be able to:

- Create Deployments, Services, Routes, ConfigMaps, Secrets, and PersistentVolumeClaims in `agentic-software-factory`
- Create and view Tekton `PipelineRun` and `TaskRun` objects in `agentic-software-factory`
- Push and pull images to the namespace ImageStream (for agent images built in-cluster)

## Deploy

### Prerequisites

Before running the install script, ensure you have:

1. An OpenShift cluster with **OpenShift AI 3.4** installed and the Llama Stack Operator set to **Managed** in your `DataScienceCluster`.
2. **`oc`** installed and logged in to the target cluster.
3. **vLLM** (or another OpenAI-compatible endpoint) reachable from `agentic-software-factory`. Set `VLLM_URL` in `deploy/.env` (preferred) or in `apps/llama-stack-kube-github/openshift/configmap-mcp-endpoints.yaml` if you are applying the gateway overlay by hand.
4. A **GitHub personal access token** with scopes required by your GitHub MCP toolsets. `deploy/deploy.sh` creates Secret `github-mcp-pat` from `GITHUB_PAT` in `deploy/.env`—use a raw token value, not a `Bearer` prefix. Factory agents talk only to Llama Stack; GitHub access is via the gateway MCP connector.

### Installation

1. Clone this repository:

   ```bash
   git clone https://github.com/YOUR_ORG/agentic-software-factory.git
   cd agentic-software-factory
   ```

2. Configure deployment secrets (not committed to git):

   ```bash
   cp deploy/env.example deploy/.env
   # Edit deploy/.env — at minimum set GITHUB_PAT and VLLM_URL
   ```

   | Variable | Required | Description |
   |----------|----------|-------------|
   | `GITHUB_PAT` | **Yes** | Raw GitHub PAT for `github-mcp-pat` (no `Bearer ` prefix) |
   | `VLLM_URL` | **Yes** | vLLM OpenAI base URL reachable from `agentic-software-factory` (must end with `/v1`) |
   | `VLLM_API_TOKEN` | No | vLLM bearer token if enforced (default `fake`) |
   | `BUILD_DEVELOPER_AGENT` | No | Build and push Developer image from `apps/developer-agent` (default `1`) |
   | `BUILD_SPEC_COLLECTOR` | No | Build and push Spec collector image from `apps/spec-collector` (default `1`) |
   | `BUILD_SCRIBE_AGENT` | No | Build and push Scribe agent image from `apps/scribe-agent` (default `1`) |
   | `BUILD_REVIEW_AGENT` | No | Build and push Review agent image from `apps/review-agent` (default `1`) |
   | `BUILD_FIXER_AGENT` | No | Build and push Fixer agent image from `apps/fixer-agent` (default `1`) |
   | `BUILD_RUMMAGER_AGENT` | No | Build and push Rummager agent image from `apps/rummager-agent` (default `1`) |
   | `WORKLOAD_NAMESPACE` | No | If the demo app / Tekton pipelines live in another namespace, grant `kubernetes-mcp` read RBAC there (namespace must exist). Also defaults `FACTORY_WATCH_NAMESPACE` when unset |
   | `FACTORY_GIT_CLONE_URL` | No | Shared target **application** GitHub repo (ConfigMap `factory-agent-config`) |
   | `FACTORY_GIT_BRANCH` | No | Shared target branch |
   | `FACTORY_WATCH_NAMESPACE` | No | Shared namespace for Fixer/Rummager watches (default deploy namespace) |
   | `FACTORY_EVENT_HANDOFF` | No | When `true`, Scribe→Developer→Review use HTTP handoff; Developer/Review do not poll for work |
   | `FACTORY_HANDOFF_PORT` | No | Handoff listen/target port (default `8090`) |
   | `DEVELOPER_HANDOFF_URL` | No | Scribe → Developer notify URL when handoff is on |
   | `REVIEW_HANDOFF_URL` | No | Developer → Review notify URL when handoff is on |
   | `FACTORY_MLFLOW_ENABLED` | No | When `true`, agents emit GenAI traces to MLflow (requires RHOAI MLflow on cluster) |
   | `MLFLOW_TRACKING_URI` | No | MLflow tracking URL (in-cluster: `https://mlflow.redhat-ods-applications.svc:8443`) |
   | `MLFLOW_TRACKING_AUTH` | No | Auth mode (default `kubernetes-namespaced`) |
   | `MLFLOW_EXPERIMENT_NAME` | No | Experiment name (default `agentic-software-factory`) |
   | `MLFLOW_TRACKING_INSECURE_TLS` | No | Set `true` for in-cluster MLflow with cluster-signed TLS |
   | `LLAMA_STACK_MODEL_ID` | No | Optional model pin for all agents (else first model from Llama Stack) |
   | `DEVELOPER_GIT_CLONE_URL` | No | Legacy alias → written into `FACTORY_GIT_CLONE_URL` when unset |
   | `DEVELOPER_GIT_BRANCH` | No | Legacy alias → written into `FACTORY_GIT_BRANCH` when unset |
   | `DEVELOPER_ISSUE_LABEL` | No | Override Developer issue label filter |
   | `SCRIBE_GIT_CLONE_URL` | No | Optional Scribe-only repo override (else shared `FACTORY_*`) |
   | `SCRIBE_GIT_BRANCH` | No | Optional Scribe-only branch override |
   | `REVIEW_GIT_CLONE_URL` | No | Optional Review-only repo override |
   | `REVIEW_GIT_BRANCH` | No | Optional Review-only PR base override |
   | `FIXER_WATCH_NAMESPACE` | No | Optional Fixer-only watch ns (else `FACTORY_WATCH_NAMESPACE`) |
   | `FIXER_PIPELINE_NAME` | No | Tekton `Pipeline` name Fixer reacts to (default `redhat-screensaver-build`) |
   | `FIXER_POLL_INTERVAL_SECONDS` | No | Sleep between Fixer polls (default `120`) |
   | `FIXER_MAX_COMPLETION_AGE_SECONDS` | No | Cold-start lookback only (default `120`); later polls use a saved completion cursor |
   | `RUMMAGER_WATCH_NAMESPACE` | No | Optional Rummager-only watch ns (else `FACTORY_WATCH_NAMESPACE`) |
   | `RUMMAGER_POD_LABEL_NAME` / `RUMMAGER_POD_LABEL_VALUE` | No | Pod selector (default `app` / `redhat-screensaver`) |
   | `RUMMAGER_GIT_REPOSITORY` | No | Optional `owner/repo` override (else derived from `FACTORY_GIT_CLONE_URL`) |
   | `RUMMAGER_GIT_BRANCH` | No | Optional branch override (else `FACTORY_GIT_BRANCH`) |

3. Deploy the stack:

   ```bash
   chmod +x deploy/deploy.sh deploy/delete.sh
   ./deploy/deploy.sh
   ```

   The deploy script applies the AI gateway (Llama Stack + MCP servers; MCP connectors come from `config.yaml`) with your `GITHUB_PAT` and `VLLM_URL`, applies shared `factory-agent-config`, provisions the shared requirements PVC, builds and deploys the **spec collector** (unless `BUILD_SPEC_COLLECTOR=0`), builds and deploys the **Scribe** agent (unless `BUILD_SCRIBE_AGENT=0`), builds and deploys the **Developer** agent (unless `BUILD_DEVELOPER_AGENT=0`), builds and deploys the **Review** agent (unless `BUILD_REVIEW_AGENT=0`), builds and deploys the **Fixer** agent (unless `BUILD_FIXER_AGENT=0`), and builds and deploys the **Rummager** agent (unless `BUILD_RUMMAGER_AGENT=0`). When `FACTORY_MLFLOW_ENABLED=true`, `deploy.sh` also applies `deploy/mlflow-agent-rbac.yaml` so agent service accounts can write traces. Optional agent egress NetworkPolicies live in `deploy/agent-network-policies.yaml` (apply manually; see `docs/known-gaps.md`). Point agents at any GitHub app via `FACTORY_GIT_CLONE_URL` (or legacy `DEVELOPER_GIT_CLONE_URL`; see [Sample / BYO workload](docs/sample-workload.md)); Fixer watches Tekton `PipelineRun`s via `FIXER_PIPELINE_NAME` (namespace from `FACTORY_WATCH_NAMESPACE`); Rummager watches labeled pods via `RUMMAGER_POD_LABEL_*`.

### Validating the deployment

1. Confirm core platform pods are running:

   ```bash
   oc get pods,svc,route -n agentic-software-factory
   oc get llamastackdistribution -n agentic-software-factory
   ```

2. Open the **spec collector** Route and save a short requirement (you can include multiple features; unrelated lines are ignored):

   ```bash
   oc get route spec-collector -n agentic-software-factory -o jsonpath='{.spec.host}{"\n"}'
   ```

   Type text in the UI and click **Save specification**. Confirm the **Scribe** agent creates one GitHub issue per actionable item (`oc logs -l app=scribe-agent -n agentic-software-factory`). The UI shows a persistent **AI pipeline input** notice: submissions feed downstream AI agents—verify requirements and review generated issues and code before acting on them.

3. Point agents at a GitHub application repo and (optionally) deploy that app separately — see [Sample / BYO workload](docs/sample-workload.md). For the sample screensaver:

   ```bash
   # In deploy/.env — shared via factory-agent-config
   # FACTORY_GIT_CLONE_URL=https://github.com/earvonen/redhat-screensaver.git
   # FACTORY_GIT_BRANCH=test
   # (or legacy DEVELOPER_GIT_CLONE_URL / DEVELOPER_GIT_BRANCH)

   # Deploy UI from the external repo checkout (not this monorepo):
   #   cd /path/to/redhat-screensaver && oc apply -f openshift/ -n agentic-software-factory
   #   … then binary or Tekton build from that tree …
   oc get route redhat-screensaver -n agentic-software-factory -o jsonpath='{.spec.host}{"\n"}'
   ```

4. Confirm the **Developer** agent opens a pull request for each labeled issue (`oc logs -l app=developer-agent -n agentic-software-factory`). To exercise the full Scribe → Developer → Review path from the CLI (with `FACTORY_EVENT_HANDOFF=true`), run `./scripts/submit-test-spec.sh` — it POSTs a unique spec to the spec-collector Route.

5. Confirm the **Review** agent merges each PR that matches its linked issue (`oc logs -l app=review-agent -n agentic-software-factory`). A multi-feature note should produce multiple issues and PRs; Review processes them independently.

6. Break the configured Tekton `Pipeline` (e.g. push a failing commit) and confirm the **Fixer** agent picks up the failed `PipelineRun` and opens (or dry-runs, if `FIXER_DRY_RUN_NO_PR=true`) a fix pull request (`oc logs -l app=fixer-agent -n agentic-software-factory`).

7. Run bundled Llama Stack + MCP smoke tests:

   ```bash
   cd apps/llama-stack-kube-github
   export LLAMA_STACK_BASE_URL="https://$(oc get route llamastack -n agentic-software-factory -o jsonpath='{.spec.host}')"
   ./call-llama-with-github.sh YOUR_GITHUB_USERNAME
   ./call-llama-with-kubernetes.sh
   ```

8. Confirm the **Rummager** agent files a GitHub issue when error lines appear in demo application logs (queried via **Kubernetes MCP** through the gateway; `oc logs -l app=rummager-agent -n agentic-software-factory`).

9. **Optional — MLflow tracing:** With RHOAI MLflow enabled on the cluster, set `FACTORY_MLFLOW_ENABLED=true`, `MLFLOW_TRACKING_URI`, and `MLFLOW_TRACKING_INSECURE_TLS=true` (for in-cluster TLS) in `deploy/.env`, then redeploy. Submit a spec via the UI or `./scripts/submit-test-spec.sh`. Open the MLflow UI (from your `MLflow` CR `status.url`) and search experiment `agentic-software-factory`.

   Each agent emits **one trace per business outcome** (not one trace per poll tick). Poll discovery (`list` issues, PRs, PipelineRuns, or pods) is intentionally untraced; MCP and LLM steps nest under the work-unit root span:

   | Agent | Root span | One trace covers |
   |-------|-----------|------------------|
   | Scribe | `scribe.process_text_file` | One spec `.txt` → issue(s) created |
   | Developer | `developer.process_issue` | One GitHub issue → PR (includes handoff `issue_read`) |
   | Review | `review.process_pull` | One PR → verdict / merge |
   | Fixer | `fixer.process_failed_run` | One failed `PipelineRun` → fix PR |
   | Rummager | `rummager.inspect_pod` | One pod inspection → optional incident / issue |

   Traces are tagged `factory.agent` (e.g. `scribe-agent`) and the request preview starts with `agent=<name>` for UI search. Filter examples: `tag.factory.agent = 'developer-agent'`. Root span outputs include outcome metadata (issue URLs, PR links, merge verdict, `status=no_error`, and similar).

### Delete

To remove the quickstart:

```bash
./deploy/delete.sh
# or: OPENSHIFT_NAMESPACE=agentic-software-factory oc delete namespace agentic-software-factory
```

This removes all factory workloads in that namespace (agents, demo app, Llama Stack distribution, MCP Deployments, Routes, PVCs, and Tekton resources).

**Not removed:** cluster-wide OpenShift AI operators, the `DataScienceCluster`, or Tekton operator installs. Cluster administrators manage those separately.

## Repository structure

```
.
├── apps/
│   ├── llama-stack-kube-github/   # AI gateway: Llama Stack + vLLM + GitHub/K8s MCP
│   ├── developer-agent/           # Developer agent (issue → PR)
│   ├── review-agent/              # Review agent (PR → merge when spec matches)
│   ├── spec-collector/            # Requirement capture UI → shared PVC
│   ├── scribe-agent/              # PV text → GitHub issues
│   ├── fixer-agent/               # Tekton failure → fix PR
│   └── rummager-agent/            # labeled pod log errors → GitHub issues (RCA)
├── deploy/
│   ├── deploy.sh                  # Deploy full stack (requires GITHUB_PAT, VLLM_URL)
│   ├── delete.sh                  # Delete the factory namespace
│   ├── factory-agent-config.yaml  # Shared agent settings (repo, branch, namespace, Llama Stack URL)
│   ├── mlflow-agent-rbac.yaml     # MLflow RoleBindings for agent service accounts (when tracing on)
│   ├── agent-network-policies.yaml # Optional agent egress (apply manually)
│   ├── requirements-pvc.yaml      # Shared PVC for spec-collector + Scribe
│   └── env.example                # Copy to deploy/.env (gitignored)
├── scripts/
│   └── submit-test-spec.sh        # POST a test spec to spec-collector (e2e Scribe→Developer→Review)
├── docs/
│   ├── images/                    # Architecture diagrams and screenshots
│   ├── known-gaps.md              # Level 2 catalog backlog / remaining gaps
│   └── sample-workload.md         # BYO / external sample GitHub app
├── LICENSE
└── README.md
```

## References

- [Red Hat OpenShift AI documentation](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.4)
- [Working with Llama Stack on OpenShift AI](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.4/html-single/working_with_llama_stack/)
- [AI quickstart catalog](https://docs.redhat.com/en/learn/ai-quickstarts)
- [Llama Stack documentation](https://llamastack.github.io/docs/)
- [GitHub MCP Server](https://github.com/github/github-mcp-server)
- [Sample workload (BYO / redhat-screensaver)](docs/sample-workload.md)
- [AI quickstart contributing guide](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/CONTRIBUTING.md)

## Technical details

| Component | Role | Notes |
|-----------|------|-------|
| **AI gateway** (`llama-stack-kube-github`) | Single contact point for agents | Hosts Llama Stack, routes inference to **vLLM**, and exposes **MCP** connectors for GitHub and Kubernetes/OpenShift—including Tekton status and application logs. The in-cluster **GitHub MCP** pod runs `github-mcp-server` + PAT-injecting nginx + a small **resource→text flatten** sidecar so Llama Stack forwards real `get_file_contents` bodies (MCP `resource` blocks are otherwise dropped). Agents set `LLAMA_STACK_BASE_URL` only; they do not call GitHub, the Kubernetes API, or cluster observability endpoints directly. |
| **Spec collector** | Requirement text → shared PVC | Browser UI; writes `spec-*.txt` to `factory-requirements` for Scribe. Persistent **AI pipeline input** badge reminds users to verify AI outputs. |
| **Scribe** | PV text → GitHub issues | **Only agent with direct filesystem access:** reads the shared PV mount. Uses the gateway for LLM parsing and GitHub MCP issue creation. |
| **Developer** | Labeled issues → pull requests | Uses the gateway exclusively for the coding loop and GitHub MCP. |
| **Review** | Open PRs → merge when spec matches | Uses the gateway for PR/issue context and merge; no git clone. |
| **Fixer** | Failed Tekton runs → fix PR | Uses the gateway for RCA, **Kubernetes MCP** (Tekton/pipeline status), and **GitHub MCP** (fix pull request) |
| **Rummager** | Error logs → GitHub issues | Uses the gateway for RCA, **Kubernetes MCP** (application logs), and **GitHub MCP** (issue filing) |
| **MLflow observability** | GenAI traces (optional) | When `FACTORY_MLFLOW_ENABLED=true`, all five agents emit nested spans to the RHOAI MLflow tracking server—one trace per outcome with `factory.agent` tags. Implemented in each agent's `observability.py`. |
| **Sample / BYO app** | External GitHub workload | **Not in this repo.** Configure `FACTORY_GIT_CLONE_URL`; deploy the running UI from that app’s own manifests. See [docs/sample-workload.md](docs/sample-workload.md). |

Except for the Scribe agent's read of the shared PV, no agent accesses cluster resources locally. The gateway consolidates **LLM** access and **MCP connectors** (`github`, `openshift` in stack config; agents may reference them via ids like `mcp-github`) so each agent shares the same inference endpoint. Deploy and configure the gateway first; agents depend on it at runtime.

Component-specific manifests, environment variables, and troubleshooting live under each `apps/<name>/README.md`.

## Tags

- **Industry:** Media and IT services
- **Product:** Red Hat OpenShift AI
- **Use case:** Productivity, automation
- **Partner:** N/A
- **Contributor org:** Red Hat
