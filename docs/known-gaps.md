# Known gaps

Open items after Level 1 (Community) publication. Revisit after each monorepo change.

Level 1 packaging, org handoff, and gateway compliance (all agents via Llama Stack Responses API + MCP only; no direct GitHub/kube clients) are complete.

## Event handoff

Opt-in `FACTORY_EVENT_HANDOFF` so Scribe → Developer → Review wake peers over in-cluster HTTP instead of polling (saves tokens). Implemented for all three agents: when enabled, Developer and Review do not poll for work.

## MLflow agent observability

Optional GenAI tracing from all five agents to the RHOAI-managed MLflow tracking server. Set `FACTORY_MLFLOW_ENABLED=true` and `MLFLOW_TRACKING_URI` in `deploy/.env` (in-cluster example: `https://mlflow.redhat-ods-applications.svc:8443` with `MLFLOW_TRACKING_INSECURE_TLS=true`). `deploy.sh` applies `deploy/mlflow-agent-rbac.yaml` (RoleBindings to `mlflow-operator-mlflow-integration` for agent service accounts). Traces are tagged `factory.agent` and include `agent=<name>` in the request preview for UI search. Each agent produces **one trace per business outcome** (spec file, issue, PR review, failed PipelineRun, or pod inspection); poll `list` helpers are untraced so MLflow rows map to real work. Nested spans cover work-unit handlers, Llama Stack `responses.create`, MCP tool invokes, and workspace tools. The cluster `MLflow` CR is a platform prerequisite (not created by `deploy.sh`). If you use optional egress NetworkPolicies, re-apply `deploy/agent-network-policies.yaml` so agents can reach MLflow on TCP **8443** in `redhat-ods-applications`.

## Level 2 — Catalog (deferred backlog)

Track for redhat.com publication ([PUBLISHING.md](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/PUBLISHING.md)):

| Item | Status |
|------|--------|
| Arcade + video for “See it in action” | Deferred (screenshots + validation steps stand in for now) |
| Content Toolbox / trademark / WCAG polish pass | Deferred |
| Submit submodule PR to [ai-quickstart-pub](https://github.com/rh-ai-quickstart/ai-quickstart-pub) | Deferred |
| Optional: apply NetworkPolicies by default in `deploy.sh` | Deferred |
| Optional: deeper Fixer/Rummager guided validation in README | Deferred |

Optional agent egress hardening already lives in `deploy/agent-network-policies.yaml` (DNS 53+5353 + TCP **8321** in-namespace; TCP **8090** peer handoff when used; TCP **8443** to RHOAI MLflow when tracing is on). It is **not** applied by `deploy/deploy.sh` — apply manually when desired:

```bash
oc apply -f deploy/agent-network-policies.yaml -n agentic-software-factory
```
