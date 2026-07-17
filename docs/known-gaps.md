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

## Agent network isolation

Agents have **no direct GitHub client code** (no git clone/push; GitHub only via Llama Stack). Optional egress hardening lives in `deploy/agent-network-policies.yaml` (DNS 53+5353 + TCP **8321** in-namespace). **Not applied by `deploy/deploy.sh`** — apply manually when desired:

```bash
oc apply -f deploy/agent-network-policies.yaml -n agentic-demo
```

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**Agent pods could reach github.com**~~ | git clone / git push | **Fixed:** removed from agent code; GitHub only via gateway |
| ~~**Egress NetworkPolicy broke DNS**~~ | OpenShift CoreDNS uses pod port **5353** | **Fixed:** optional manifest allows DNS 53+5353 to `openshift-dns` |
| ~~**End-to-end validation under policy**~~ | Cluster | **Fixed (2026-07-16):** spec → Scribe issue #129 → Developer [PR #130](https://github.com/earvonen/redhat-screensaver/pull/130) with policies applied |

## AI gateway — GitHub MCP content forwarding

| Gap | Location | Fix direction |
|-----|----------|---------------|
| ~~**`get_file_contents` bodies dropped**~~ | GitHub MCP returns file text as MCP `resource`; Llama Stack Responses forwards only `type=text` | **Fixed:** `mcp-flatten` sidecar (`openshift/github-mcp-flatten-proxy.py`) rewrites resources → text before nginx exposes `:8080` |

## Quickstart publication (ongoing)

See root `README.md` and [rh-ai-quickstart CONTRIBUTING](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/CONTRIBUTING.md). Outstanding blockers include missing agents (Fixer, Rummager) and “See it in action” demo assets.

| Item | Status |
|------|--------|
| **Spec collector** (`apps/spec-collector/`) | Implemented; deploy via `deploy/deploy.sh` + `factory-requirements` PVC |
| **Sample workload** | **External** (not packaged here). Agents use `*_GIT_CLONE_URL`; see [sample-workload.md](sample-workload.md). Optional demo: [redhat-screensaver](https://github.com/earvonen/redhat-screensaver) |
| **Scribe agent** (`apps/scribe-agent/`) | Implemented; reads shared PVC, creates GitHub issues via gateway (evidence verify on `SCRIBE_GIT_BRANCH`) |
| **Developer agent** (`apps/developer-agent/`) | Implemented; issues → PRs via gateway only (no direct GitHub egress) |
| **Review agent** (`apps/review-agent/`) | Implemented; open PRs → merge when linked issue is satisfied |
| **Agent NetworkPolicies** | Optional (`deploy/agent-network-policies.yaml`); not applied by `deploy.sh` |
| **Spec → Scribe → Developer → Review** | Validated (2026-07-17): e.g. issue [#135](https://github.com/earvonen/redhat-screensaver/issues/135) through merge; earlier under optional NetworkPolicies: #129 → [PR #130](https://github.com/earvonen/redhat-screensaver/pull/130) |
| **Unified deploy** | Gateway + spec collector + Scribe + Developer + Review (no in-repo demo app) |
