#!/usr/bin/env bash
# Tear down the agentic software factory namespace.
#
# Usage:
#   ./deploy/delete.sh
#   OPENSHIFT_NAMESPACE=my-ns ./deploy/delete.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -f "${ROOT}/deploy/.env" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "${ROOT}/deploy/.env"
  set +a
fi

NAMESPACE="${OPENSHIFT_NAMESPACE:-agentic-software-factory}"

if ! command -v oc >/dev/null 2>&1; then
  echo "error: oc not found in PATH" >&2
  exit 1
fi

if ! oc whoami >/dev/null 2>&1; then
  echo "error: oc is not logged in" >&2
  exit 1
fi

echo "==> Deleting namespace ${NAMESPACE}" >&2
if oc get namespace "${NAMESPACE}" >/dev/null 2>&1; then
  oc delete namespace "${NAMESPACE}" --wait=true
  echo "==> Namespace ${NAMESPACE} deleted" >&2
else
  echo "==> Namespace ${NAMESPACE} not found; nothing to delete" >&2
fi

echo "==> Note: cluster-wide OpenShift AI / Tekton operators are not removed" >&2
