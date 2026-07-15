# Known gaps

Tracked architecture and quickstart items to resolve before publication. Revisit after each monorepo change.

## Developer agent — gateway compliance (must fix)

The Developer agent (`apps/developer-agent/`) does not yet match the factory rule that **all GitHub and cluster access goes through the Llama Stack AI gateway** (`apps/llama-stack-kube-github/`). Only the Scribe agent may use direct filesystem access (shared PV).

| Gap | Location | Fix direction |
|-----|----------|---------------|
| **Git clone reads GitHub directly** | `main.py` → `git_repo.clone_repository()` | Remove git clone; fetch repo content via GitHub MCP through the gateway |
| **Git push writes GitHub directly** | `main.py` → `git_repo.commit_branch_and_push()` when `GITHUB_TOKEN` is set | Remove git push; publish branches and files via GitHub MCP through the gateway |
| **MCP tool calls bypass Llama Stack on 0.7.x** | `connector_tools.invoke_mcp_on_connector()` POSTs to `github-mcp` directly (chat-loop tools, PR creation) | Route remaining invokes through Responses API MCP tools |
| ~~**Poll bypasses Llama Stack**~~ | ~~poll called github-mcp directly~~ | **Fixed:** poll uses `POST /v1/responses` with MCP tool config; Llama Stack executes `list_issues` against `github-mcp` |
| **Stale README** | `apps/developer-agent/README.md` claims `tool_runtime.invoke_tool` and git-only token scope | Update after code changes; align with root `README.md` gateway model |

**Audit date:** 2026-07-15  
**Target stack:** Llama Stack 0.7.x on OpenShift AI 3.4

## Quickstart publication (ongoing)

See root `README.md` and [rh-ai-quickstart CONTRIBUTING](https://github.com/rh-ai-quickstart/ai-quickstart-contrib/blob/main/CONTRIBUTING.md). Outstanding blockers include missing agents (Scribe, Review, Fixer, Rummager), screensaver demo, end-to-end validation with Scribe, and “See it in action” demo assets.

| Item | Status |
|------|--------|
| **Spec collector** (`apps/spec-collector/`) | Implemented; deploy via `deploy/deploy.sh` + `factory-requirements` PVC |
| **Scribe agent** | Not implemented; reads `spec-*.txt` from shared PVC |
| **Unified deploy** | Gateway + spec collector + Developer; other agents not yet wired |
