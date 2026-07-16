# Known gaps

Tracked architecture and quickstart items to resolve before publication. Revisit after each monorepo change.

## Developer agent — gateway compliance (must fix)

The Developer agent (`apps/developer-agent/`) does not yet match the factory rule that **all GitHub and cluster access goes through the Llama Stack AI gateway** (`apps/llama-stack-kube-github/`). Only the Scribe agent may use direct filesystem access (shared PV).

| Gap | Location | Fix direction |
|-----|----------|---------------|
| **Git clone reads GitHub directly** | `main.py` → `git_repo.clone_repository()` (Developer + Scribe) | Remove git clone; fetch repo content via GitHub MCP through the gateway |
| **Git push writes GitHub directly** | `main.py` → `git_repo.commit_branch_and_push()` when `GITHUB_TOKEN` is set | Remove git push; publish branches and files via GitHub MCP through the gateway |
| **MCP tool calls bypass Llama Stack on 0.7.x** | `connector_tools.invoke_mcp_on_connector()` in **Developer** chat loop | Route remaining invokes through Responses API MCP tools |
| ~~**Poll bypasses Llama Stack**~~ | ~~Developer poll called github-mcp directly~~ | **Fixed:** Developer poll uses `POST /v1/responses` with MCP tool config |
| ~~**Single-shot GitHub MCP bypasses stack**~~ | ~~Developer PR create + Scribe issue create used direct MCP POST~~ | **Fixed:** PR and issue creation use `POST /v1/responses` |
| **Stale README** | `apps/developer-agent/README.md` claims `tool_runtime.invoke_tool` and git-only token scope | Update after code changes; align with root `README.md` gateway model |

**Audit date:** 2026-07-15  
**Target stack:** Llama Stack 0.7.x on OpenShift AI 3.4

## Scribe agent — gateway compliance (partial)

Scribe (`apps/scribe-agent/`) reads the shared PVC at `/app/specs` (correct factory pattern). GitHub issue creation and the research loop use the Responses API on 0.7.x; workspace file tools still run in the agent pod.

| Gap | Location | Fix direction |
|-----|----------|---------------|
| **Git clone reads GitHub directly** | `git_repo.clone_repository()` for README context | Same as Developer — GitHub MCP through gateway |
| **Research loop may create issues itself** | Model calls `issue_write` during Responses research instead of returning JSON for `create_issue_via_mcp` | **Todo:** exclude create tools from research MCP `allowed_tools`, and/or retry when `_parse_issue_plan` fails; today issues can still be filed but skip labels/dry-run/body formatting |
| ~~**Issue create via direct MCP POST**~~ | ~~`connector_tools.invoke_mcp_on_connector()` on 0.7.x~~ | **Fixed:** `create_issue_via_mcp` uses `POST /v1/responses` |
| ~~**Chat loop uses client-side MCP**~~ | ~~`llama_tools.run_tool_assisted_fix()`~~ | **Fixed:** research loop uses Responses API; MCP server-side, workspace tools via `function_call_output` resume |

## Quickstart publication (ongoing)

See root `README.md` and [rh-ai-quickstart CONTRIBUTING](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/CONTRIBUTING.md). Outstanding blockers include missing agents (Review, Fixer, Rummager), screensaver demo, end-to-end validation, and “See it in action” demo assets.

| Item | Status |
|------|--------|
| **Spec collector** (`apps/spec-collector/`) | Implemented; deploy via `deploy/deploy.sh` + `factory-requirements` PVC |
| **Scribe agent** (`apps/scribe-agent/`) | Implemented; reads shared PVC, creates GitHub issues via gateway |
| **Unified deploy** | Gateway + spec collector + Scribe + Developer |
