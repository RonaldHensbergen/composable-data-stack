#!/usr/bin/env bash
# Create (or reuse) this worktree's local k3s cluster and load the profile's
# locally built images into it.
#
# Only ever touches the cluster named after this branch: no `k3d cluster delete
# --all`, no `docker prune`, nothing that reaches a sibling worktree.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/k8s/k3d-env.sh
source "${SCRIPT_DIR}/k3d-env.sh"

mkdir -p "$(dirname "$CDS_KUBECONFIG")"

# Nested-VM backend (CDS_VM_CLUSTER=1, set by .woodpecker/k8s-e2e-vm.yml): the
# cluster already runs as k3s inside qemu VMs (scripts/ci/nested-vm.sh), so
# there is no k3d and no host docker — point kubectl at the VM kubeconfig and
# import the locally built images into node0 over ssh (k3s ctr) instead of
# `k3d image import`.
if [[ "${CDS_VM_CLUSTER:-0}" == "1" ]]; then
  cp "$CDS_VM_KUBECONFIG" "$CDS_KUBECONFIG"
  chmod 600 "$CDS_KUBECONFIG"
  echo "==> using nested-VM k3s cluster (context $CDS_CONTEXT)"
  kubectl --context "$CDS_CONTEXT" wait --for=condition=Ready node --all --timeout=600s
  ssh_cmd="$("$CDS_REPO_ROOT/scripts/ci/nested-vm.sh" node-ssh --state-dir "$CDS_VM_STATE_DIR" --node 0)"
  for image in "${CDS_LOCAL_IMAGES[@]}"; do
    tar="$CDS_REPO_ROOT/.ci-tmp/k8s-img-$(echo "$image" | tr '/:' '__').tar"
    if [[ -s "$tar" ]]; then
      echo "    importing $image into the VM node"
      $ssh_cmd "k3s ctr -n k8s.io images import -" < "$tar" >/dev/null
    else
      echo "    $image NOT BUILT (run scripts/k8s/build-images.sh first)"
    fi
  done
  kubectl --context "$CDS_CONTEXT" create namespace "$CDS_NAMESPACE" \
    --dry-run=client -o yaml | kubectl --context "$CDS_CONTEXT" apply -f - >/dev/null
  echo
  cds_k3d_summary
  exit 0
fi

if k3d cluster list "$CDS_CLUSTER" >/dev/null 2>&1; then
  echo "==> cluster ${CDS_CLUSTER} already exists"
else
  echo "==> creating cluster ${CDS_CLUSTER}"
  cds_require_free_ports \
    api "$CDS_API_PORT" \
    load-balancer "$CDS_LB_PORT" \
    dagster "$CDS_DAGSTER_PORT" \
    superset "$CDS_SUPERSET_PORT"
  k3d cluster create "$CDS_CLUSTER" \
    --api-port "127.0.0.1:${CDS_API_PORT}" \
    --port "127.0.0.1:${CDS_DAGSTER_PORT}:30300@server:0" \
    --port "127.0.0.1:${CDS_SUPERSET_PORT}:30808@server:0" \
    --k3s-arg "--disable=traefik@server:0" \
    --k3s-arg "--kubelet-arg=feature-gates=KubeletInUserNamespace=true@server:0" \
    --wait
fi

k3d kubeconfig get "$CDS_CLUSTER" > "$CDS_KUBECONFIG"
chmod 600 "$CDS_KUBECONFIG"

echo "==> waiting for the node to be Ready"
kubectl --context "$CDS_CONTEXT" wait --for=condition=Ready node --all --timeout=120s

# A node under disk pressure taints itself and every Pod stays Pending with no
# obvious cause, so say so plainly rather than letting the deploy hang.
if kubectl --context "$CDS_CONTEXT" get nodes -o jsonpath='{.items[*].spec.taints[*].key}' \
   | tr ' ' '\n' | grep -q 'disk-pressure'; then
  echo "ERROR node carries a disk-pressure taint. Free space in the Docker VM" >&2
  echo "      (docker builder prune -af; docker image prune -af), then run:" >&2
  echo "      docker restart k3d-${CDS_CLUSTER}-server-0" >&2
  exit 1
fi

echo "==> importing locally built images"
for image in "${CDS_LOCAL_IMAGES[@]}"; do
  if docker image inspect "$image" >/dev/null 2>&1; then
    echo "    $image"
    k3d image import "$image" --cluster "$CDS_CLUSTER" >/dev/null
  else
    echo "    $image NOT BUILT (run scripts/k8s/build-images.sh first)" >&2
  fi
done

kubectl --context "$CDS_CONTEXT" create namespace "$CDS_NAMESPACE" \
  --dry-run=client -o yaml | kubectl --context "$CDS_CONTEXT" apply -f - >/dev/null

echo
cds_k3d_summary
