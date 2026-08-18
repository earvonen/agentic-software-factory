#!/usr/bin/env bash
# Deploy the agentic software factory from this monorepo.
#
# Required environment (export or deploy/.env):
#   GITHUB_PAT   Raw GitHub PAT for github-mcp (no "Bearer " prefix)
#   VLLM_URL     OpenAI-compatible vLLM base URL, must end with /v1
#
# Deploys: AI gateway, shared factory-agent-config, requirements PVC, spec collector,
# scribe, developer, review, fixer, and rummager agents. Enabled image builds run in parallel.
#
# Shared knobs (repo/branch, Llama Stack URL, watch namespace) → factory-agent-config.
# Agent-only knobs stay in each *-agent-config ConfigMap.
#
# Optional: WORKLOAD_NAMESPACE — if the sample app / Tekton pipelines run outside the
# factory namespace, deploy grants the kubernetes-mcp ServiceAccount read access there
# (Role + RoleBinding). Defaults FACTORY_WATCH_NAMESPACE to the same value when unset.
#
# Usage:
#   cp deploy/env.example deploy/.env   # edit values
#   ./deploy/deploy.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

require_oc() {
  if ! command -v oc >/dev/null 2>&1; then
    echo "error: oc not found in PATH" >&2
    exit 1
  fi
  if ! oc whoami >/dev/null 2>&1; then
    echo "error: oc is not logged in" >&2
    exit 1
  fi
}

load_deploy_env() {
  if [[ -f "${ROOT}/deploy/.env" ]]; then
    echo "==> Loading ${ROOT}/deploy/.env" >&2
    set -a
    # shellcheck source=/dev/null
    source "${ROOT}/deploy/.env"
    set +a
  fi
}

require_env() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "error: ${name} is required (export it or set it in deploy/.env)" >&2
    exit 1
  fi
}

normalize_vllm_url() {
  local url="${1%/}"
  if [[ "${url}" != */v1 ]]; then
    echo "error: VLLM_URL must end with /v1 (got: ${url})" >&2
    exit 1
  fi
  printf '%s' "${url}"
}

render_gateway_overlay() {
  local namespace="$1"
  local vllm_url="$2"
  local github_pat="$3"
  local vllm_api_token="${4:-fake}"

  local tmp
  tmp="$(mktemp -d)"
  cp -a "${ROOT}/apps/llama-stack-kube-github/openshift/." "${tmp}/"

  python3 - "${tmp}/configmap-mcp-endpoints.yaml" "${vllm_url}" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
vllm_url = sys.argv[2]
text = path.read_text()
lines = []
replaced = False
for line in text.splitlines():
    if line.strip().startswith("VLLM_URL:"):
        lines.append(f'  VLLM_URL: "{vllm_url}"')
        replaced = True
    else:
        lines.append(line)
if not replaced:
    raise SystemExit("VLLM_URL key not found in configmap-mcp-endpoints.yaml")
path.write_text("\n".join(lines) + "\n")
PY

  oc create secret generic github-mcp-pat \
    --namespace="${namespace}" \
    --from-literal=GITHUB_PERSONAL_ACCESS_TOKEN="${github_pat}" \
    --dry-run=client -o yaml >"${tmp}/github-mcp-secret.yaml"

  oc create secret generic llamastack-credentials \
    --namespace="${namespace}" \
    --from-literal=vllm-api-token="${vllm_api_token}" \
    --dry-run=client -o yaml >"${tmp}/secret.yaml"

  printf '%s' "${tmp}"
}

apply_gateway_overlay() {
  local overlay_dir="$1"
  local namespace="$2"

  echo "==> Ensuring namespace ${namespace}" >&2
  oc apply -f "${overlay_dir}/namespace.yaml"

  local fsgroup=""
  for _ in $(seq 1 30); do
    fsgroup="$(oc get namespace "${namespace}" -o jsonpath='{.metadata.annotations.openshift\.io/sa\.scc\.uid-range}' 2>/dev/null | cut -d/ -f1)"
    if [[ -n "${fsgroup}" ]]; then
      break
    fi
    sleep 1
  done

  if [[ -z "${fsgroup}" ]]; then
    echo "error: namespace ${namespace} has no openshift.io/sa.scc.uid-range annotation" >&2
    exit 1
  fi

  echo "==> Applying AI gateway overlay (github-mcp fsGroup=${fsgroup})" >&2
  oc kustomize "${overlay_dir}" \
    | sed "s/^\([[:space:]]*fsGroup:\) [0-9][0-9]*/\1 ${fsgroup}/" \
    | oc apply -f -
}

# Grant factory kubernetes-mcp SA read access in a workload namespace (demo app / Tekton).
# No-op when workload_ns is empty or equals the factory namespace (already covered by gateway Role).
apply_kubernetes_mcp_workload_rbac() {
  local factory_ns="$1"
  local workload_ns="$2"

  if [[ -z "${workload_ns}" || "${workload_ns}" == "${factory_ns}" ]]; then
    return 0
  fi

  if ! oc get namespace "${workload_ns}" >/dev/null 2>&1; then
    echo "error: WORKLOAD_NAMESPACE=${workload_ns} does not exist; create it (and deploy the app) first" >&2
    exit 1
  fi

  echo "==> Granting kubernetes-mcp (SA ${factory_ns}/kubernetes-mcp) read access in ${workload_ns}" >&2
  oc apply -f - <<EOF
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: kubernetes-mcp-namespace-reader
  namespace: ${workload_ns}
rules:
  - apiGroups: ["", "apps", "batch", "networking.k8s.io", "rbac.authorization.k8s.io", "route.openshift.io", "tekton.dev"]
    resources: ["*"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: kubernetes-mcp-namespace-reader
  namespace: ${workload_ns}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: kubernetes-mcp-namespace-reader
subjects:
  - kind: ServiceAccount
    name: kubernetes-mcp
    namespace: ${factory_ns}
EOF
}

apply_shared_storage() {
  local namespace="$1"
  echo "==> Applying shared requirements PVC" >&2
  oc apply -f "${ROOT}/deploy/requirements-pvc.yaml" -n "${namespace}"
}

# Patch ConfigMap data keys in a multi-doc YAML: replace existing keys; insert missing ones after `data:`.
# Args: src dest, then KEY=VALUE pairs (empty values are skipped).
_patch_configmap_data() {
  local src="$1"
  local dest="$2"
  shift 2
  python3 - "${src}" "${dest}" "$@" <<'PY'
import sys
from pathlib import Path

src, dest = Path(sys.argv[1]), Path(sys.argv[2])
updates: dict[str, str] = {}
for arg in sys.argv[3:]:
    if "=" not in arg:
        continue
    key, value = arg.split("=", 1)
    if value:
        updates[key] = value
text = src.read_text().splitlines()
out: list[str] = []
seen: set[str] = set()
in_data = False
for line in text:
    stripped = line.strip()
    if stripped == "data:":
        in_data = True
        out.append(line)
        continue
    if in_data and line and not line[0].isspace() and not line.startswith("#"):
        in_data = False
    replaced = False
    if in_data:
        for key, value in updates.items():
            if stripped.startswith(f"{key}:"):
                out.append(f'  {key}: "{value}"')
                seen.add(key)
                replaced = True
                break
    if not replaced:
        out.append(line)
missing = [k for k in updates if k not in seen]
if missing:
    inserted: list[str] = []
    for line in out:
        inserted.append(line)
        if line.strip() == "data:":
            for key in missing:
                inserted.append(f'  {key}: "{updates[key]}"')
            missing = []
    out = inserted
dest.write_text("\n".join(out) + "\n")
PY
}

apply_factory_agent_config() {
  local namespace="$1"
  local manifest="${ROOT}/deploy/factory-agent-config.yaml"
  local tmp
  tmp="$(mktemp)"

  local clone_url="${FACTORY_GIT_CLONE_URL:-${DEVELOPER_GIT_CLONE_URL:-}}"
  local branch="${FACTORY_GIT_BRANCH:-${DEVELOPER_GIT_BRANCH:-}}"
  local watch_ns="${FACTORY_WATCH_NAMESPACE:-${OPENSHIFT_NAMESPACE:-${namespace}}}"
  local model_id="${LLAMA_STACK_MODEL_ID:-}"
  local llama_url="${LLAMA_STACK_BASE_URL:-}"
  local event_handoff="${FACTORY_EVENT_HANDOFF:-}"
  local handoff_port="${FACTORY_HANDOFF_PORT:-}"
  local mlflow_enabled="${FACTORY_MLFLOW_ENABLED:-}"
  local mlflow_uri="${MLFLOW_TRACKING_URI:-}"
  local mlflow_auth="${MLFLOW_TRACKING_AUTH:-}"
  local mlflow_experiment="${MLFLOW_EXPERIMENT_NAME:-}"
  local mlflow_insecure_tls="${MLFLOW_TRACKING_INSECURE_TLS:-}"

  _patch_configmap_data "${manifest}" "${tmp}" \
    "FACTORY_GIT_CLONE_URL=${clone_url}" \
    "FACTORY_GIT_BRANCH=${branch}" \
    "FACTORY_WATCH_NAMESPACE=${watch_ns}" \
    "LLAMA_STACK_MODEL_ID=${model_id}" \
    "LLAMA_STACK_BASE_URL=${llama_url}" \
    "FACTORY_EVENT_HANDOFF=${event_handoff}" \
    "FACTORY_HANDOFF_PORT=${handoff_port}" \
    "FACTORY_MLFLOW_ENABLED=${mlflow_enabled}" \
    "MLFLOW_TRACKING_URI=${mlflow_uri}" \
    "MLFLOW_TRACKING_AUTH=${mlflow_auth}" \
    "MLFLOW_EXPERIMENT_NAME=${mlflow_experiment}" \
    "MLFLOW_TRACKING_INSECURE_TLS=${mlflow_insecure_tls}"

  echo "==> Applying shared factory-agent-config" >&2
  # Server-side apply so ConfigMap data is fully replaced (drops stale keys from older deploys).
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

apply_mlflow_agent_rbac() {
  local namespace="$1"
  local enabled="${FACTORY_MLFLOW_ENABLED:-}"
  case "${enabled,,}" in
    1 | true | yes) ;;
    *)
      return 0
      ;;
  esac

  echo "==> Applying MLflow RBAC for factory agent service accounts" >&2
  oc apply -f "${ROOT}/deploy/mlflow-agent-rbac.yaml" -n "${namespace}"
}

build_spec_collector_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/spec-collector"

  echo "==> Building Spec collector image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig spec-collector -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=spec-collector \
      --to=spec-collector:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig spec-collector -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build spec-collector --from-dir="${app_dir}" --follow -n "${namespace}"
}

apply_spec_collector() {
  local namespace="$1"
  local deploy_dir="${ROOT}/apps/spec-collector/deploy"

  echo "==> Applying Spec collector manifests" >&2
  oc apply -f "${deploy_dir}/deployment.yaml" -n "${namespace}"
  oc apply -f "${deploy_dir}/service.yaml" -n "${namespace}"
  oc apply -f "${deploy_dir}/route.yaml" -n "${namespace}"
}

apply_scribe_agent() {
  local namespace="$1"
  local manifest="${ROOT}/apps/scribe-agent/deploy/openshift.yaml"
  local tmp
  tmp="$(mktemp)"

  # Shared repo/branch come from factory-agent-config; optional SCRIBE_* override this pod only.
  _patch_configmap_data "${manifest}" "${tmp}" \
    "SCRIBE_AGENT_IMPLEMENTATION_LABEL=${SCRIBE_AGENT_IMPLEMENTATION_LABEL:-}" \
    "SCRIBE_GIT_CLONE_URL=${SCRIBE_GIT_CLONE_URL:-}" \
    "SCRIBE_GIT_BRANCH=${SCRIBE_GIT_BRANCH:-}" \
    "DEVELOPER_HANDOFF_URL=${DEVELOPER_HANDOFF_URL:-}"

  echo "==> Applying Scribe agent manifests" >&2
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

build_scribe_agent_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/scribe-agent"

  echo "==> Building Scribe agent image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig scribe-agent -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=scribe-agent \
      --to=scribe-agent:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig scribe-agent -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build scribe-agent --from-dir="${app_dir}" --follow -n "${namespace}"
}

apply_developer_agent() {
  local namespace="$1"
  local manifest="${ROOT}/apps/developer-agent/deploy/openshift.yaml"
  local tmp
  tmp="$(mktemp)"

  # DEVELOPER_GIT_* feed factory-agent-config; only issue label stays here by default.
  _patch_configmap_data "${manifest}" "${tmp}" \
    "DEVELOPER_ISSUE_LABEL=${DEVELOPER_ISSUE_LABEL:-}" \
    "REVIEW_HANDOFF_URL=${REVIEW_HANDOFF_URL:-}"

  echo "==> Applying Developer agent manifests" >&2
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

build_developer_agent_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/developer-agent"

  echo "==> Building Developer agent image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig developer-agent -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=developer-agent \
      --to=developer-agent:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig developer-agent -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build developer-agent --from-dir="${app_dir}" --follow -n "${namespace}"
}

apply_review_agent() {
  local namespace="$1"
  local manifest="${ROOT}/apps/review-agent/deploy/openshift.yaml"
  local tmp
  tmp="$(mktemp)"

  # Shared repo/branch from factory-agent-config; optional REVIEW_* override this pod only.
  _patch_configmap_data "${manifest}" "${tmp}" \
    "REVIEW_GIT_CLONE_URL=${REVIEW_GIT_CLONE_URL:-}" \
    "REVIEW_GIT_BRANCH=${REVIEW_GIT_BRANCH:-}" \
    "REVIEW_MERGE_METHOD=${REVIEW_MERGE_METHOD:-}"

  echo "==> Applying Review agent manifests" >&2
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

build_review_agent_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/review-agent"

  echo "==> Building Review agent image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig review-agent -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=review-agent \
      --to=review-agent:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig review-agent -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build review-agent --from-dir="${app_dir}" --follow -n "${namespace}"
}

apply_fixer_agent() {
  local namespace="$1"
  local manifest="${ROOT}/apps/fixer-agent/deploy/openshift.yaml"
  local tmp
  tmp="$(mktemp)"

  # Watch namespace defaults to FACTORY_WATCH_NAMESPACE; FIXER_WATCH_NAMESPACE overrides this pod.
  _patch_configmap_data "${manifest}" "${tmp}" \
    "FIXER_PIPELINE_NAME=${FIXER_PIPELINE_NAME:-}" \
    "FIXER_WATCH_NAMESPACE=${FIXER_WATCH_NAMESPACE:-}" \
    "FIXER_POLL_INTERVAL_SECONDS=${FIXER_POLL_INTERVAL_SECONDS:-}" \
    "FIXER_MAX_COMPLETION_AGE_SECONDS=${FIXER_MAX_COMPLETION_AGE_SECONDS:-}"

  echo "==> Applying Fixer agent manifests" >&2
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

build_fixer_agent_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/fixer-agent"

  echo "==> Building Fixer agent image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig fixer-agent -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=fixer-agent \
      --to=fixer-agent:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig fixer-agent -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build fixer-agent --from-dir="${app_dir}" --follow -n "${namespace}"
}

apply_rummager_agent() {
  local namespace="$1"
  local manifest="${ROOT}/apps/rummager-agent/deploy/openshift.yaml"
  local tmp
  tmp="$(mktemp)"

  local rummager_watch="${RUMMAGER_WATCH_NAMESPACE:-${RUMMAGER_KUBERNETES_NAMESPACE:-}}"

  # Shared repo/branch/namespace from factory-agent-config; agent keys override when set.
  _patch_configmap_data "${manifest}" "${tmp}" \
    "RUMMAGER_POD_LABEL_NAME=${RUMMAGER_POD_LABEL_NAME:-}" \
    "RUMMAGER_POD_LABEL_VALUE=${RUMMAGER_POD_LABEL_VALUE:-}" \
    "RUMMAGER_KUBERNETES_NAMESPACE=${rummager_watch}" \
    "RUMMAGER_GIT_REPOSITORY=${RUMMAGER_GIT_REPOSITORY:-}" \
    "RUMMAGER_GIT_CLONE_URL=${RUMMAGER_GIT_CLONE_URL:-}" \
    "RUMMAGER_GIT_BRANCH=${RUMMAGER_GIT_BRANCH:-}" \
    "RUMMAGER_POLL_INTERVAL_SECONDS=${RUMMAGER_POLL_INTERVAL_SECONDS:-}" \
    "RUMMAGER_LOG_MAX_AGE_SECONDS=${RUMMAGER_LOG_MAX_AGE_SECONDS:-}"

  echo "==> Applying Rummager agent manifests" >&2
  oc apply --server-side --force-conflicts -f "${tmp}" -n "${namespace}"
  rm -f "${tmp}"
}

build_rummager_agent_image() {
  local namespace="$1"
  local app_dir="${ROOT}/apps/rummager-agent"

  echo "==> Building Rummager agent image into namespace ${namespace}" >&2
  oc apply -f "${app_dir}/deploy/imagestream.yaml" -n "${namespace}"

  if ! oc get buildconfig rummager-agent -n "${namespace}" >/dev/null 2>&1; then
    oc new-build --binary \
      --name=rummager-agent \
      --to=rummager-agent:latest \
      -n "${namespace}" \
      --strategy=docker
  fi

  oc patch buildconfig rummager-agent -n "${namespace}" --type=merge -p \
    '{"spec":{"strategy":{"dockerStrategy":{"dockerfilePath":"Containerfile"}}}}'

  oc start-build rummager-agent --from-dir="${app_dir}" --follow -n "${namespace}"
}

load_deploy_env
require_oc

NAMESPACE="${OPENSHIFT_NAMESPACE:-agentic-software-factory}"
GITHUB_PAT="${GITHUB_PAT:-${GITHUB_PERSONAL_ACCESS_TOKEN:-}}"
VLLM_URL="${VLLM_URL:-}"
VLLM_API_TOKEN="${VLLM_API_TOKEN:-fake}"
BUILD_DEVELOPER_AGENT="${BUILD_DEVELOPER_AGENT:-1}"
BUILD_SPEC_COLLECTOR="${BUILD_SPEC_COLLECTOR:-1}"
BUILD_SCRIBE_AGENT="${BUILD_SCRIBE_AGENT:-1}"
BUILD_REVIEW_AGENT="${BUILD_REVIEW_AGENT:-1}"
BUILD_FIXER_AGENT="${BUILD_FIXER_AGENT:-1}"
BUILD_RUMMAGER_AGENT="${BUILD_RUMMAGER_AGENT:-1}"

# Namespace where the demo app / Tekton pipelines live (may differ from the factory ns).
# Also accepted via FACTORY_WATCH_NAMESPACE when that points outside the factory ns.
WORKLOAD_NAMESPACE="${WORKLOAD_NAMESPACE:-}"
if [[ -z "${WORKLOAD_NAMESPACE}" \
  && -n "${FACTORY_WATCH_NAMESPACE:-}" \
  && "${FACTORY_WATCH_NAMESPACE}" != "${NAMESPACE}" ]]; then
  WORKLOAD_NAMESPACE="${FACTORY_WATCH_NAMESPACE}"
fi
if [[ -n "${WORKLOAD_NAMESPACE}" && -z "${FACTORY_WATCH_NAMESPACE:-}" ]]; then
  FACTORY_WATCH_NAMESPACE="${WORKLOAD_NAMESPACE}"
fi

require_env GITHUB_PAT
require_env VLLM_URL
VLLM_URL="$(normalize_vllm_url "${VLLM_URL}")"

DEPLOY_START_EPOCH="$(date +%s)"

echo "==> Deploying agentic software factory to namespace ${NAMESPACE}" >&2
echo "    VLLM_URL=${VLLM_URL}" >&2
if [[ -n "${WORKLOAD_NAMESPACE}" && "${WORKLOAD_NAMESPACE}" != "${NAMESPACE}" ]]; then
  echo "    WORKLOAD_NAMESPACE=${WORKLOAD_NAMESPACE} (kubernetes-mcp cross-namespace read)" >&2
fi

OVERLAY_DIR="$(render_gateway_overlay "${NAMESPACE}" "${VLLM_URL}" "${GITHUB_PAT}" "${VLLM_API_TOKEN}")"
BUILD_LOG_DIR="$(mktemp -d)"
trap 'rm -rf "${OVERLAY_DIR}" "${BUILD_LOG_DIR}"' EXIT

apply_gateway_overlay "${OVERLAY_DIR}" "${NAMESPACE}"
apply_kubernetes_mcp_workload_rbac "${NAMESPACE}" "${WORKLOAD_NAMESPACE}"

apply_shared_storage "${NAMESPACE}"
apply_factory_agent_config "${NAMESPACE}"
apply_mlflow_agent_rbac "${NAMESPACE}"

echo "==> Restarting Llama Stack to pick up ConfigMap env (VLLM_URL, MCP URLs)" >&2
oc rollout restart deployment/llamastack -n "${NAMESPACE}" >/dev/null 2>&1 || true
if oc get deployment llamastack -n "${NAMESPACE}" >/dev/null 2>&1; then
  oc rollout status deployment/llamastack -n "${NAMESPACE}" --timeout=180s >/dev/null 2>&1 || \
    echo "warning: llamastack rollout did not finish within 180s; check: oc get pods -n ${NAMESPACE} -l app=llama-stack" >&2
fi

# --- Image builds (parallel) -------------------------------------------------
maybe_start_build() {
  local flag="$1"
  local name="$2"
  local fn="$3"
  if [[ "${flag}" == "1" ]]; then
    echo "==> Scheduling ${name} image build (parallel)" >&2
    (
      set -euo pipefail
      "${fn}" "${NAMESPACE}"
    ) >"${BUILD_LOG_DIR}/${name}.log" 2>&1 &
    BUILD_PIDS+=("$!")
    BUILD_NAMES+=("${name}")
  else
    echo "==> Skipping ${name} image build (${flag})" >&2
  fi
}

BUILD_PIDS=()
BUILD_NAMES=()

echo "==> Starting enabled image builds in parallel" >&2
maybe_start_build "${BUILD_SPEC_COLLECTOR}" spec-collector build_spec_collector_image
maybe_start_build "${BUILD_SCRIBE_AGENT}" scribe-agent build_scribe_agent_image
maybe_start_build "${BUILD_DEVELOPER_AGENT}" developer-agent build_developer_agent_image
maybe_start_build "${BUILD_REVIEW_AGENT}" review-agent build_review_agent_image
maybe_start_build "${BUILD_FIXER_AGENT}" fixer-agent build_fixer_agent_image
maybe_start_build "${BUILD_RUMMAGER_AGENT}" rummager-agent build_rummager_agent_image

BUILD_FAIL=0
for i in "${!BUILD_PIDS[@]}"; do
  pid="${BUILD_PIDS[$i]}"
  name="${BUILD_NAMES[$i]}"
  if wait "${pid}"; then
    echo "==> ${name} image build succeeded" >&2
  else
    echo "error: ${name} image build failed (last lines of ${BUILD_LOG_DIR}/${name}.log):" >&2
    tail -n 50 "${BUILD_LOG_DIR}/${name}.log" >&2 || true
    BUILD_FAIL=1
  fi
done

if [[ "${BUILD_FAIL}" -ne 0 ]]; then
  echo "error: one or more image builds failed; not applying agent manifests" >&2
  exit 1
fi

# --- Apply manifests (after images are ready) --------------------------------
apply_spec_collector "${NAMESPACE}"
apply_scribe_agent "${NAMESPACE}"
apply_developer_agent "${NAMESPACE}"
apply_review_agent "${NAMESPACE}"
apply_fixer_agent "${NAMESPACE}"
apply_rummager_agent "${NAMESPACE}"

echo "==> Restarting agents to pick up factory-agent-config / agent ConfigMaps" >&2
for dep in scribe-agent developer-agent review-agent fixer-agent rummager-agent; do
  oc rollout restart "deployment/${dep}" -n "${NAMESPACE}" >/dev/null 2>&1 || true
done

echo "==> Deployment complete. Resources in ${NAMESPACE}:" >&2
oc get deploy,pods,svc,route -n "${NAMESPACE}" 2>/dev/null || true

DEPLOY_ELAPSED_SEC="$(( $(date +%s) - DEPLOY_START_EPOCH ))"
DEPLOY_ELAPSED_MIN="$(( DEPLOY_ELAPSED_SEC / 60 ))"
DEPLOY_ELAPSED_REM="$(( DEPLOY_ELAPSED_SEC % 60 ))"
echo "==> Deploy finished in ${DEPLOY_ELAPSED_MIN}m ${DEPLOY_ELAPSED_REM}s (${DEPLOY_ELAPSED_SEC}s total)" >&2
