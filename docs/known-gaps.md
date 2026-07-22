# Known gaps

Open items after Level 1 (Community) publication. Revisit after each monorepo change.

Level 1 packaging, org handoff, and gateway compliance (all agents via Llama Stack Responses API + MCP only; no direct GitHub/kube clients) are complete.

## Level 2 — Catalog (deferred backlog)

Track for redhat.com publication ([PUBLISHING.md](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/PUBLISHING.md)):

| Item | Status |
|------|--------|
| Arcade + video for “See it in action” | Deferred (screenshots + validation steps stand in for now) |
| Content Toolbox / trademark / WCAG polish pass | Deferred |
| Submit submodule PR to [ai-quickstart-pub](https://github.com/rh-ai-quickstart/ai-quickstart-pub) | Deferred |
| Optional: apply NetworkPolicies by default in `deploy.sh` | Deferred |
| Optional: deeper Fixer/Rummager guided validation in README | Deferred |

Optional agent egress hardening already lives in `deploy/agent-network-policies.yaml` (DNS 53+5353 + TCP **8321** in-namespace). It is **not** applied by `deploy/deploy.sh` — apply manually when desired:

```bash
oc apply -f deploy/agent-network-policies.yaml -n agentic-software-factory
```
