# Sample / bring-your-own workload

The factory is **workload-agnostic**. Agents never embed an application; they act on whatever GitHub repository you configure.

## Point agents at a repo

Set the shared GitHub URL once via `deploy/.env` (see `deploy/env.example`). Deploy writes it into ConfigMap `factory-agent-config`; every agent `envFrom`s that map (plus a thin per-agent map).

```bash
FACTORY_GIT_CLONE_URL=https://github.com/org/your-app.git
FACTORY_GIT_BRANCH=main
# Legacy aliases still work (copied into FACTORY_* when FACTORY_* unset):
# DEVELOPER_GIT_CLONE_URL=https://github.com/org/your-app.git
# DEVELOPER_GIT_BRANCH=main
# Optional per-agent overrides (written only into that agent's ConfigMap):
# SCRIBE_GIT_CLONE_URL=
# REVIEW_GIT_CLONE_URL=
```

Then run `./deploy/deploy.sh` (or re-apply `factory-agent-config` + agent ConfigMaps). Agents use that URL only to resolve `owner/repo` and to drive GitHub MCP — they do not clone into the factory image builds.

## Sample app (optional, external)

For a walkthrough, use a **separate** demo repository such as [redhat-screensaver](https://github.com/earvonen/redhat-screensaver) (Node bouncing-logo app with its own `openshift/` + `tekton/` manifests). That app is **not** packaged in this monorepo so the factory stays general.

1. Point `FACTORY_GIT_CLONE_URL` (or `DEVELOPER_GIT_CLONE_URL`) at that repo / branch.
2. Deploy the app into `agentic-software-factory` (or another namespace) from **that** checkout, for example:

   ```bash
   cd /path/to/redhat-screensaver
   git checkout test   # or main
   oc apply -f openshift/ -n agentic-software-factory
   # Build once (binary) or use the repo's Tekton Pipeline with git-revision=test
   oc new-build --binary --name=redhat-screensaver --to=redhat-screensaver:latest \
     -n agentic-software-factory --strategy=docker || true
   oc patch buildconfig redhat-screensaver -n agentic-software-factory --type=merge -p \
     '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'
   oc start-build redhat-screensaver --from-dir=. --follow -n agentic-software-factory
   oc get route redhat-screensaver -n agentic-software-factory -o jsonpath='{.spec.host}{"\n"}'
   ```

   If the app and its Tekton pipelines run in a **different** namespace than the factory (`OPENSHIFT_NAMESPACE`), set in `deploy/.env` before `./deploy/deploy.sh`:

   ```bash
   WORKLOAD_NAMESPACE=my-app-ns
   # optional; deploy defaults this from WORKLOAD_NAMESPACE when unset:
   # FACTORY_WATCH_NAMESPACE=my-app-ns
   ```

   That grants the factory `kubernetes-mcp` ServiceAccount read access in `my-app-ns` so Fixer/Rummager can list PipelineRuns and pod logs there.
3. After agents merge PRs to GitHub, rebuild/redeploy the sample app from that repo (binary build or Tekton) so the cluster UI matches `main`/`test`.

## Bring your own

Any GitHub-hosted app works if MCP tools can list issues, read files, open PRs, and (for Review) merge. Prefer a small public or PAT-accessible repo for demos. Cluster deploy of the running UI is entirely up to you — ImageStream, Helm, or an existing Deployment — as long as agents and humans share the same GitHub source of truth.
