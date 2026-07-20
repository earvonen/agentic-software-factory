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

Software teams lose time translating ideas into tickets, implementations, reviews, and production fixes. This quickstart demonstrates an **agentic software factory**: a set of specialized AI agents that collaborate around a GitHub-hosted application—so you can watch the full development lifecycle run with minimal manual handoffs. A small external sample (e.g. a bouncing-logo screensaver) is optional; the factory itself is workload-agnostic.

After deploying, you can write requirements in the **spec collector** UI, let agents file and implement GitHub work, automatically review pull requests against the original spec, repair broken Tekton pipelines, and open issues when application logs show errors.

## Detailed description

Product owners and engineers often brainstorm in documents, chat, or ad hoc notes. Turning those notes into tracked work, correct implementations, and stable releases still depends on humans copying context between tools. The agentic software factory closes that gap by chaining agents that each own one step of delivery.

The **Scribe** agent is the only agent that reads cluster data from a local mount: it reads text files from the shared persistent volume written by the **spec collector**, then uses the **AI gateway** to break them into GitHub issues. The **Developer** agent watches for issues labeled for automation, implements changes in the application repository, and opens pull requests—all through the gateway. The **Review** agent compares each open pull request against the originating issue via the gateway; when the implementation matches the spec, it approves and merges. The **Fixer** agent queries Tekton pipeline status through the gateway's **Kubernetes MCP**, performs root-cause analysis, and opens fix pull requests when it can. The **Rummager** agent queries demo application logs through the same **Kubernetes MCP**, investigates error patterns, and files GitHub issues with root-cause analysis via **GitHub MCP** when it finds likely defects.

At the center sits the **AI gateway** (`apps/llama-stack-kube-github`): a **Llama Stack** deployment that abstracts **LLM inference** (via **vLLM**) and in-cluster **MCP servers** for **GitHub** and **Kubernetes/OpenShift**. Except for the Scribe agent's read of the shared PV, every agent talks only to this gateway—for model reasoning, GitHub API actions, application logs, and Tekton status—instead of holding separate credentials or direct cluster clients.

Together with an optional **sample application** on **Red Hat® OpenShift® AI**, the quickstart shows how agentic AI can accelerate delivery while keeping humans in control of GitHub and cluster boundaries.

### See it in action

An interactive Arcade and video walkthrough are planned for a later revision of this quickstart. Until then, follow [Validating the deployment](#validating-the-deployment) to exercise the factory end to end on your own cluster.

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

**Demo application and agents (combined, excluding inference)**

- CPU: 4 vCPU requested / 8 vCPU limit across agent Deployments
- Memory: 8 GiB requested / 16 GiB limit across agent Deployments
- Storage: 10 GiB persistent volume for shared requirement files and Llama Stack state

**LLM inference (vLLM on OpenShift AI)**

- CPU: 8 vCPU requested / 16 vCPU limit
- Memory: 32 GiB requested / 64 GiB limit
- GPU: 1 NVIDIA GPU with at least 24 GiB VRAM (for example NVIDIA L4, A10, L40S, or T4 class accelerators)
- Storage: 50 GiB for model weights (exact size depends on the model you serve)

> **Note:** If you use an external model endpoint instead of in-cluster vLLM, the GPU node is not required on your factory namespace; you still need network access from Llama Stack to that endpoint.

### Minimum software requirements

Tested with:

- **Red Hat OpenShift** 4.16 or later
- **Red Hat OpenShift AI** 3.4 (RHOAI self-managed)
- **Llama Stack** 0.7.x via the RHOAI-managed Llama Stack Operator (`registry.redhat.io/rhoai/odh-llama-stack-core-rhel9:v3.4`)
- **vLLM** serving an OpenAI-compatible `/v1` API reachable from namespace `agentic-demo`
- **Tekton Pipelines** operator (for Fixer agent pipeline monitoring)
- **GitHub** repository and personal access token for MCP GitHub tools
- Client tools: `oc` CLI 4.16+, `python3` 3.12+ (for bundled validation scripts), `git`

### Required user permissions

**One-time cluster setup (cluster administrator)**

- Install **Red Hat OpenShift AI** and enable the Llama Stack Operator in the `DataScienceCluster`
- Ensure the cluster can pull `registry.redhat.io` images (global pull secret)
- Install Tekton Pipelines if not already present

**Day-to-day deploy and use (namespace user)**

After the platform prerequisites exist, a regular OpenShift user with permission to create and manage resources in namespace **`agentic-demo`** can deploy and operate the factory without cluster-admin access. That user must be able to:

- Create Deployments, Services, Routes, ConfigMaps, Secrets, and PersistentVolumeClaims in `agentic-demo`
- Create and view Tekton `PipelineRun` and `TaskRun` objects in `agentic-demo`
- Push and pull images to the namespace ImageStream (for agent images built in-cluster)

## Deploy

### Prerequisites

Before running the install script, ensure you have:

1. A **Red Hat OpenShift** cluster with **OpenShift AI 3.4** installed and the Llama Stack Operator set to **Managed** in your `DataScienceCluster`.
2. **`oc`** installed and logged in to the target cluster.
3. **vLLM** (or another OpenAI-compatible endpoint) reachable from `agentic-demo`; set `VLLM_URL` in `apps/llama-stack-kube-github/openshift/configmap-mcp-endpoints.yaml` before deploy if the default Service URL does not match your environment.
4. A **GitHub personal access token** with scopes required by your GitHub MCP toolsets. Store it in Secret `github-mcp-pat` (see `apps/llama-stack-kube-github/openshift/github-mcp-secret.yaml`)—use a raw token value, not a `Bearer` prefix. Factory agents talk only to Llama Stack; GitHub access is via the gateway MCP connector.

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
   | `VLLM_URL` | **Yes** | vLLM OpenAI base URL reachable from `agentic-demo` (must end with `/v1`) |
   | `VLLM_API_TOKEN` | No | vLLM bearer token if enforced (default `fake`) |
   | `BUILD_DEVELOPER_AGENT` | No | Build and push Developer image from `apps/developer-agent` (default `1`) |
   | `BUILD_SPEC_COLLECTOR` | No | Build and push Spec collector image from `apps/spec-collector` (default `1`) |
   | `BUILD_SCRIBE_AGENT` | No | Build and push Scribe agent image from `apps/scribe-agent` (default `1`) |
   | `BUILD_REVIEW_AGENT` | No | Build and push Review agent image from `apps/review-agent` (default `1`) |
   | `BUILD_FIXER_AGENT` | No | Build and push Fixer agent image from `apps/fixer-agent` (default `1`) |
   | `BUILD_RUMMAGER_AGENT` | No | Build and push Rummager agent image from `apps/rummager-agent` (default `1`) |
   | `FACTORY_GIT_CLONE_URL` | No | Shared target **application** GitHub repo (ConfigMap `factory-agent-config`) |
   | `FACTORY_GIT_BRANCH` | No | Shared target branch |
   | `FACTORY_WATCH_NAMESPACE` | No | Shared namespace for Fixer/Rummager watches (default deploy namespace) |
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
   | `FIXER_MAX_COMPLETION_AGE_SECONDS` | No | Only consider failures whose `completionTime` is within this window (default `120`, same as poll) |
   | `RUMMAGER_WATCH_NAMESPACE` | No | Optional Rummager-only watch ns (else `FACTORY_WATCH_NAMESPACE`) |
   | `RUMMAGER_POD_LABEL_NAME` / `RUMMAGER_POD_LABEL_VALUE` | No | Pod selector (default `app` / `redhat-screensaver`) |
   | `RUMMAGER_GIT_REPOSITORY` | No | Optional `owner/repo` override (else derived from `FACTORY_GIT_CLONE_URL`) |
   | `RUMMAGER_GIT_BRANCH` | No | Optional branch override (else `FACTORY_GIT_BRANCH`) |

3. Deploy the stack:

   ```bash
   chmod +x deploy/deploy.sh
   ./deploy/deploy.sh
   ```

   The deploy script applies the AI gateway (Llama Stack + MCP servers; MCP connectors come from `config.yaml`) with your `GITHUB_PAT` and `VLLM_URL`, applies shared `factory-agent-config`, provisions the shared requirements PVC, builds and deploys the **spec collector** (unless `BUILD_SPEC_COLLECTOR=0`), builds and deploys the **Scribe** agent (unless `BUILD_SCRIBE_AGENT=0`), builds and deploys the **Developer** agent (unless `BUILD_DEVELOPER_AGENT=0`), builds and deploys the **Review** agent (unless `BUILD_REVIEW_AGENT=0`), builds and deploys the **Fixer** agent (unless `BUILD_FIXER_AGENT=0`), and builds and deploys the **Rummager** agent (unless `BUILD_RUMMAGER_AGENT=0`). Optional agent egress NetworkPolicies live in `deploy/agent-network-policies.yaml` (apply manually; see `docs/known-gaps.md`). Point agents at any GitHub app via `FACTORY_GIT_CLONE_URL` (or legacy `DEVELOPER_GIT_CLONE_URL`; see [Sample / BYO workload](docs/sample-workload.md)); Fixer watches Tekton `PipelineRun`s via `FIXER_PIPELINE_NAME` (namespace from `FACTORY_WATCH_NAMESPACE`); Rummager watches labeled pods via `RUMMAGER_POD_LABEL_*`.

### Validating the deployment

1. Confirm core platform pods are running:

   ```bash
   oc get pods,svc,route -n agentic-demo
   oc get llamastackdistribution -n agentic-demo
   ```

2. Open the **spec collector** Route and save a short requirement:

   ```bash
   oc get route spec-collector -n agentic-demo -o jsonpath='{.spec.host}{"\n"}'
   ```

   Type text in the UI and click **Save specification**. Confirm the **Scribe** agent creates GitHub issues from that file (check `oc logs -l app=scribe-agent -n agentic-demo`).

3. Point agents at a GitHub application repo and (optionally) deploy that app separately — see [Sample / BYO workload](docs/sample-workload.md). For the sample screensaver:

   ```bash
   # In deploy/.env — shared via factory-agent-config
   # FACTORY_GIT_CLONE_URL=https://github.com/earvonen/redhat-screensaver.git
   # FACTORY_GIT_BRANCH=test
   # (or legacy DEVELOPER_GIT_CLONE_URL / DEVELOPER_GIT_BRANCH)

   # Deploy UI from the external repo checkout (not this monorepo):
   #   cd /path/to/redhat-screensaver && oc apply -f openshift/ -n agentic-demo
   #   … then binary or Tekton build from that tree …
   oc get route redhat-screensaver -n agentic-demo -o jsonpath='{.spec.host}{"\n"}'
   ```

4. Label an issue for the Developer agent and confirm a pull request appears on the configured repository.

5. Confirm the **Review** agent merges (or dry-runs) the PR when it matches the linked issue (`oc logs -l app=review-agent -n agentic-demo`).

6. Break the configured Tekton `Pipeline` (e.g. push a failing commit) and confirm the **Fixer** agent picks up the failed `PipelineRun` and opens (or dry-runs, if `FIXER_DRY_RUN_NO_PR=true`) a fix pull request (`oc logs -l app=fixer-agent -n agentic-demo`).

7. Run bundled Llama Stack + MCP smoke tests:

   ```bash
   cd apps/llama-stack-kube-github
   export LLAMA_STACK_BASE_URL="https://$(oc get route llamastack -n agentic-demo -o jsonpath='{.spec.host}')"
   ./call-llama-with-github.sh YOUR_GITHUB_USERNAME
   ./call-llama-with-kubernetes.sh
   ```

8. Confirm the **Rummager** agent files a GitHub issue when error lines appear in demo application logs (queried via **Kubernetes MCP** through the gateway; `oc logs -l app=rummager-agent -n agentic-demo`).

**AI transparency in the UI:** The browser and screensaver surfaces that display AI-generated summaries or recommendations must label that content as AI-generated and show a persistent reminder to verify accuracy before acting on it. Implement visible badges or inline notices near every AI-produced element—not a one-time dismissible dialog.

### Delete

To remove the quickstart, delete the namespace:

```bash
oc delete namespace agentic-demo
```

This removes all factory workloads in that namespace (agents, demo app, Llama Stack distribution, MCP Deployments, Routes, PVCs, and Tekton resources).

**Not removed:** cluster-wide **OpenShift AI** operators, the `DataScienceCluster`, or Tekton operator installs. Cluster administrators manage those separately.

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
│   ├── factory-agent-config.yaml  # Shared agent settings (repo, branch, namespace, Llama Stack URL)
│   ├── agent-network-policies.yaml # Optional agent egress (apply manually)
│   ├── requirements-pvc.yaml      # Shared PVC for spec-collector + Scribe
│   └── env.example                # Copy to deploy/.env (gitignored)
├── docs/
│   ├── images/                    # Architecture diagrams and screenshots
│   ├── known-gaps.md              # Architecture debt and publication blockers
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

## Technical details

| Component | Role | Notes |
|-----------|------|-------|
| **AI gateway** (`llama-stack-kube-github`) | Single contact point for agents | Hosts Llama Stack, routes inference to **vLLM**, and exposes **MCP** connectors for GitHub and Kubernetes/OpenShift—including Tekton status and application logs. The in-cluster **GitHub MCP** pod runs `github-mcp-server` + PAT-injecting nginx + a small **resource→text flatten** sidecar so Llama Stack forwards real `get_file_contents` bodies (MCP `resource` blocks are otherwise dropped). Agents set `LLAMA_STACK_BASE_URL` only; they do not call GitHub, the Kubernetes API, or cluster observability endpoints directly. |
| **Spec collector** | Requirement text → shared PVC | Browser UI; writes `spec-*.txt` to `factory-requirements` for Scribe. No gateway access. |
| **Scribe** | PV text → GitHub issues | **Only agent with direct filesystem access:** reads the shared PV mount. Uses the gateway for LLM parsing and GitHub MCP issue creation. |
| **Developer** | Labeled issues → pull requests | Uses the gateway exclusively for the coding loop and GitHub MCP. |
| **Review** | Open PRs → merge when spec matches | Uses the gateway for PR/issue context and merge; no git clone. |
| **Fixer** | Failed Tekton runs → fix PR | Uses the gateway for RCA, **Kubernetes MCP** (Tekton/pipeline status), and **GitHub MCP** (fix pull request) |
| **Rummager** | Error logs → GitHub issues | Uses the gateway for RCA, **Kubernetes MCP** (application logs), and **GitHub MCP** (issue filing) |
| **Sample / BYO app** | External GitHub workload | **Not in this repo.** Configure `*_GIT_CLONE_URL`; deploy the running UI from that app’s own manifests. See [docs/sample-workload.md](docs/sample-workload.md). |

Except for the Scribe agent's read of the shared PV, no agent accesses cluster resources locally. The gateway consolidates **LLM** access and **MCP connectors** (`github`, `openshift` in stack config; agents may reference them via ids like `mcp-github`) so each agent shares the same inference endpoint. Deploy and configure the gateway first; agents depend on it at runtime.

Component-specific manifests, environment variables, and troubleshooting live under each `apps/<name>/README.md`.

## Tags

- **Title:** Deploy an agentic software factory on OpenShift AI
- **Description:** Deploy an agentic software factory where AI agents turn notes into GitHub issues, PRs, reviews, pipeline fixes, and log triage on OpenShift AI.
- **Industry:** Media and IT services
- **Product:** Red Hat OpenShift AI
- **Use case:** Productivity, automation
- **Partner:** N/A
- **Contributor org:** Red Hat
