#!/usr/bin/env bash
# Operator wrapper for running powerctl against the in-cluster coordinator Pod on talos-cp-01.
set -euo pipefail

KUBECTL_BIN="${KUBECTL_BIN:-kubectl}"
KUBECONFIG_ARGS=()
if [[ -n "${KUBECONFIG_PATH:-}" ]]; then
  KUBECONFIG_ARGS=(--kubeconfig "$KUBECONFIG_PATH")
fi

NAMESPACE="homelab-platform"
DEPLOYMENT="deploy/retained-host-coordinator"
REMOTE_CONFIG="/run/coordinator-private/private/coordinator.json"

pod_powerctl() {
  "$KUBECTL_BIN" "${KUBECONFIG_ARGS[@]}" -n "$NAMESPACE" exec "$DEPLOYMENT" -- \
    powerctl --config "$REMOTE_CONFIG" "$@"
}

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <action> <primary|secondary> [extra powerctl flags...]" >&2
  echo "Set KUBECONFIG_PATH (or KUBECONFIG) to target the talos-cp-01 admin kubeconfig." >&2
  exit 2
fi

ACTION="$1"
HOST="$2"
shift 2

if [[ "$ACTION" != "forward" ]]; then
  pod_powerctl "$ACTION" "$HOST" "$@"
  exit 0
fi

# Local workstation port-forward: only worker-local Loki requires a hold.
if [[ "$HOST" != "primary" ]]; then
  echo "forward is only supported for primary administrative services." >&2
  exit 2
fi

SERVICE=""
LOCAL_PORT="3000"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --service)
      SERVICE="${2:-}"
      shift 2
      ;;
    --local-port)
      LOCAL_PORT="${2:-}"
      shift 2
      ;;
    *)
      echo "Unsupported forward flag: $1 (expected --service and optional --local-port)" >&2
      exit 2
      ;;
  esac
done

case "$SERVICE" in
  argocd)
    exec "$KUBECTL_BIN" "${KUBECONFIG_ARGS[@]}" -n argocd port-forward \
      --address=127.0.0.1 service/argocd-server "${LOCAL_PORT}:443"
    ;;
  grafana) TARGET_NS="monitoring"; TARGET_SVC="grafana"; TARGET_PORT="3000" ;;
  prometheus) TARGET_NS="monitoring"; TARGET_SVC="prometheus"; TARGET_PORT="9090" ;;
  loki) TARGET_NS="monitoring"; TARGET_SVC="loki"; TARGET_PORT="3100" ;;
  alertmanager) TARGET_NS="monitoring"; TARGET_SVC="alertmanager"; TARGET_PORT="9093" ;;
  *)
    echo "--service must be one of: argocd, grafana, prometheus, loki, alertmanager" >&2
    exit 2
    ;;
esac

if [[ "$SERVICE" != loki ]]; then
  exec "$KUBECTL_BIN" "${KUBECONFIG_ARGS[@]}" -n "$TARGET_NS" port-forward \
    --address=127.0.0.1 "service/$TARGET_SVC" "${LOCAL_PORT}:${TARGET_PORT}"
fi

HOLD_TOKEN="forward-$(python3 -c 'import uuid; print(uuid.uuid4())')"
cleanup() {
  pod_powerctl release primary --token "$HOLD_TOKEN" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

pod_powerctl hold primary --token "$HOLD_TOKEN" --reason "administrative port forward: $SERVICE" >/dev/null
echo "Acquired hold $HOLD_TOKEN; waiting for primary admission readiness..." >&2

DEADLINE=$(( $(date +%s) + 1200 ))
while (( $(date +%s) < DEADLINE )); do
  STATUS_JSON="$(pod_powerctl status primary)"
  READY="$(STATUS_JSON="$STATUS_JSON" python3 -c '
import json, os, time
data = json.loads(os.environ["STATUS_JSON"])
state = data.get("state", {})
if state.get("paused") or state.get("phase") == "blocked":
    raise SystemExit("Host is paused or blocked; inspect powerctl status")
obs = data.get("observation", {})
fresh = (time.time() - obs.get("observed_at", 0)) < 60
print("yes" if fresh and "primary" in obs.get("admission_ready", []) else "no")
')"
  if [[ "$READY" == "yes" ]]; then
    break
  fi
  sleep 3
done

if [[ "${READY:-no}" != "yes" ]]; then
  echo "primary did not become ready within 20 minutes" >&2
  exit 1
fi

"$KUBECTL_BIN" "${KUBECONFIG_ARGS[@]}" -n "$TARGET_NS" port-forward \
  --address=127.0.0.1 "service/$TARGET_SVC" "${LOCAL_PORT}:${TARGET_PORT}"
