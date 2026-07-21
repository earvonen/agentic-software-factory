# Spec collector

Browser UI for the agentic software factory **ideation** step. Users type requirements in a text box; the app saves each submission as a plain UTF-8 **`spec-<timestamp>.txt`** file on the **shared factory PVC** (`factory-requirements`, mounted at `/app/specs`).

The **Scribe** agent (planned) reads those files from the same volume and uses the **AI gateway** to create GitHub issues. Spec collector does not call Llama Stack or GitHub.

## Features

- Single-page UI with a requirement textarea and **Save specification** button
- `POST /api/submit-spec` writes `spec-<timestamp>.txt` to `SPECS_DIR`
- Shared **ReadWriteMany** PVC so Scribe can read files the UI writes
- OpenShift **Route** for HTTPS access

## Run locally

Requires **Node.js 18+**.

```bash
cd apps/spec-collector
npm install
npm start
```

Open [http://localhost:3000](http://localhost:3000). Files land in `./specs/` by default.

| Variable | Default | Purpose |
|----------|---------|---------|
| `PORT` | `3000` | HTTP listen port |
| `SPECS_DIR` | `./specs` | Directory for saved `.txt` files |
| `MAX_SPEC_CHARS` | `262144` | Max characters per submission |

## API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Static UI |
| `POST` | `/api/submit-spec` | JSON `{ "text": string }` → writes `spec-<timestamp>.txt` |

## OpenShift deploy

Deployed by the monorepo root script:

```bash
./deploy/deploy.sh
```

Set `BUILD_SPEC_COLLECTOR=0` to skip the image build. The script applies `deploy/requirements-pvc.yaml` before the Deployment.

Manifests under `deploy/`:

| File | Purpose |
|------|---------|
| `imagestream.yaml` | `spec-collector:latest` |
| `deployment.yaml` | Deployment + PVC mount at `/app/specs` |
| `service.yaml` | Cluster Service on port 80 |
| `route.yaml` | Edge TLS Route |

```bash
oc get route spec-collector -n agentic-software-factory -o jsonpath='{.spec.host}{"\n"}'
```

## Factory integration

| Consumer | Access |
|----------|--------|
| **Spec collector** | Writes `*.txt` to PVC mount `/app/specs` |
| **Scribe agent** (`apps/scribe-agent/`) | Reads `spec-*.txt` from shared PVC at `/app/specs`; state under `.scribe/` |

No list/download HTTP API is exposed for agents — integration is **filesystem-only**, per factory architecture.

## Container image

Built in-cluster via OpenShift `BuildConfig` (`Containerfile`). Image ends with `USER 0` and `g=u` permissions so **restricted-v2** SCC can assign a namespace UID.
