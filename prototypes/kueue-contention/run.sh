#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd -- "$here/../.." && pwd)"
suite=contention
if [[ "${1:-}" == --aging ]]; then
  suite=aging
  shift
fi
source_root="${1:-$root}"
if [[ $# -gt 0 ]]; then shift; fi
work="$(mktemp -d)"
cluster="contention-461-$(basename "$work" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
export KUBECONFIG="$work/kubeconfig"
export HOMELAB_SERVICE_HOST=secondary
cleanup() {
  kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" >&2
  rm -f -- "$KUBECONFIG"
  rmdir -- "$work"
}
trap cleanup EXIT
kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" \
  --config "$here/kind.yaml" \
  --image 'kindest/node:v1.35.0@sha256:4613778f3cfcd10e615029370f5786704559103cf27bef934597ba562b269661' \
  --wait 180s >&2
helm install kueue oci://registry.k8s.io/kueue/charts/kueue --version 0.19.4 \
  --kubeconfig "$KUBECONFIG" --kube-context "kind-$cluster" \
  --namespace kueue-system --create-namespace --wait --timeout 180s \
  --values "$source_root/config/environments/kubernetes/homelab-ci/kueue-values.yaml" >&2
if [[ "$suite" == aging ]]; then
  kubectl --kubeconfig "$KUBECONFIG" config rename-context "kind-$cluster" kind-aging-464 >&2
  uv run --no-project python "$source_root/prototypes/kueue-aging/check.py" \
    --kubeconfig "$KUBECONFIG" "$@"
else
  uv run --no-project --with PyYAML==6.0.3 python "$here/check.py" \
    --cluster "$cluster" --source "$source_root" --kubeconfig "$KUBECONFIG" "$@"
fi
