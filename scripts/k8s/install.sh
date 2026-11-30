#!/usr/bin/env bash
# Render the profile to a Helm chart and install it into this worktree's cluster.
#
# The product CLI owns rendering, private temporary secret values, Helm, and
# bounded rollout checks. This wrapper supplies only worktree-specific context.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/k8s/k3d-env.sh
source "${SCRIPT_DIR}/k3d-env.sh"
cd "$CDS_REPO_ROOT"

PROFILE="${1:-profiles/local-dagster-postgres-superset/profile.yaml}"
if [[ "$#" -gt 0 ]]; then
  shift
fi
CHART_DIR="${CDS_CHART_DIR:-${CDS_REPO_ROOT}/chart}"
# Default to the venv interpreter with -m cli.main: the .venv/bin/cds
# console script's shebang points at an absolute interpreter path that only
# exists where the venv was created (breaks inside nested-run.sh siblings,
# where the workspace is mounted at its daemon-side host path).
if [[ -n "${CDS_BIN:-}" ]]; then
  CDS_CMD=("$CDS_BIN")
else
  CDS_CMD=("${CDS_REPO_ROOT}/.venv/bin/python" -m cli.main)
fi

echo "==> cds up --target helm ${CDS_RELEASE} into ${CDS_NAMESPACE}"
"${CDS_CMD[@]}" up "$PROFILE" \
  --target helm \
  --chart-dir "$CHART_DIR" \
  --namespace "$CDS_NAMESPACE" \
  --release "$CDS_RELEASE" \
  --kube-context "$CDS_CONTEXT" \
  --timeout 600 \
  "$@"

"${SCRIPT_DIR}/expose-local.sh"

echo
kubectl --context "$CDS_CONTEXT" -n "$CDS_NAMESPACE" get pods
