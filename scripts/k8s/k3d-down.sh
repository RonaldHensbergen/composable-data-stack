#!/usr/bin/env bash
# Delete only this worktree's cluster. Never --all.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/k8s/k3d-env.sh
source "${SCRIPT_DIR}/k3d-env.sh"

# Nested-VM backend: no k3d cluster exists; the VMs are torn down by
# scripts/ci/nested-vm.sh down (k8s-e2e-vm.yml), here we only drop the
# kubeconfig copy.
if [[ "${CDS_VM_CLUSTER:-0}" == "1" ]]; then
  rm -f "$CDS_KUBECONFIG"
  exit 0
fi

if k3d cluster list "$CDS_CLUSTER" >/dev/null 2>&1; then
  echo "==> deleting cluster ${CDS_CLUSTER}"
  k3d cluster delete "$CDS_CLUSTER"
else
  echo "==> cluster ${CDS_CLUSTER} does not exist"
fi
rm -f "$CDS_KUBECONFIG"
