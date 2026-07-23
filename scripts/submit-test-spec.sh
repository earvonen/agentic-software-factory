#!/usr/bin/env bash
# Submit a fixed test specification to the factory spec-collector.
#
# Usage:
#   ./scripts/submit-test-spec.sh
#   SPEC_COLLECTOR_URL=https://spec-collector-….apps.example.com ./scripts/submit-test-spec.sh
#   OPENSHIFT_NAMESPACE=agentic-software-factory ./scripts/submit-test-spec.sh
#
set -euo pipefail

SPEC_TEXT_BASE='Please double the movement speed of the moving image.'
# Scribe dedupes by content SHA-256; append a unique line so re-runs are not skipped.
SPEC_TEXT="${SPEC_TEXT_BASE}"$'\n\n'"[test-run $(date -u +%Y-%m-%dT%H:%M:%SZ)]"
NAMESPACE="${OPENSHIFT_NAMESPACE:-agentic-software-factory}"

if [[ -z "${SPEC_COLLECTOR_URL:-}" ]]; then
  if ! command -v oc >/dev/null 2>&1; then
    echo "error: set SPEC_COLLECTOR_URL or have oc logged in to resolve the route" >&2
    exit 1
  fi
  host="$(oc get route spec-collector -n "${NAMESPACE}" -o jsonpath='{.spec.host}')"
  if [[ -z "${host}" ]]; then
    echo "error: could not resolve route/spec-collector in namespace ${NAMESPACE}" >&2
    exit 1
  fi
  SPEC_COLLECTOR_URL="https://${host}"
fi

SPEC_COLLECTOR_URL="${SPEC_COLLECTOR_URL%/}"
endpoint="${SPEC_COLLECTOR_URL}/api/submit-spec"

# OpenShift edge routes often use a cluster CA curl does not trust.
CURL_INSECURE="${CURL_INSECURE:-1}"
curl_opts=()
if [[ "${CURL_INSECURE}" == "1" || "${CURL_INSECURE}" == "true" ]]; then
  curl_opts+=(-k)
fi

payload="$(SPEC_TEXT="${SPEC_TEXT}" python3 -c 'import json, os; print(json.dumps({"text": os.environ["SPEC_TEXT"]}))')"

echo "==> POST ${endpoint}" >&2
echo "    text: ${SPEC_TEXT}" >&2

curl -fsS "${curl_opts[@]}" -X POST "${endpoint}" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  --data "${payload}"
echo
