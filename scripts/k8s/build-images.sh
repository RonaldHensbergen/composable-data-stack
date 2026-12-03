#!/usr/bin/env bash
# Build the images the profile references with a compose `build:` block.
#
# The Kubernetes manifests set imagePullPolicy: Never for these, because there
# is no registry to pull them from; they reach the cluster through
# `k3d image import` in k3d-up.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/k8s/k3d-env.sh
source "${SCRIPT_DIR}/k3d-env.sh"
cd "$CDS_REPO_ROOT"

# Daemonless backend (CDS_BUILDER=kaniko, used by .woodpecker/k8s-e2e-vm.yml on
# the unprivileged shared/self-hosted agents where no docker daemon exists):
# build with the kaniko executor into docker-archive tars under .ci-tmp/,
# which k3d-up.sh imports into the nested-VM node via `k3s ctr images import`.
if [[ "${CDS_BUILDER:-docker}" == "kaniko" ]]; then
  mkdir -p .ci-tmp
  build_kaniko() {
    # $1 = image, $2 = Dockerfile, rest = --build-arg args
    local img="$1" df="$2"; shift 2
    local tar=".ci-tmp/k8s-img-$(echo "$img" | tr '/:' '__').tar"
    echo "==> building $img (kaniko, daemonless)"
    # timeout (1800s) per image so a hung build fails cleanly (#1376)
    timeout 1800s scripts/ci/kaniko-build.sh --dockerfile "$df" --context . \
      --destination "$img" --no-push --tar-path "$tar" "$@"
  }
  # cryptography 46.0.5 is pinned here, not in images/superset/requirements.txt.
  # That file requires >=48.0.1, and every version from 48 up dies with SIGILL
  # inside the Apple Silicon Docker VM, taking `import superset` with it. The
  # repo pin looks security-motivated, so lowering it is a maintainer's call;
  # this local override keeps the example profile runnable on arm64 in the
  # meantime and rides the Dockerfile's existing IMAGE_PACKAGES hook, which
  # installs after the requirements file and therefore wins.
  SUPERSET_PACKAGES="${CDS_SUPERSET_PACKAGES:-psycopg2-binary==2.9.12 cryptography==46.0.5}"
  build_kaniko local/dagster:custom images/dagster/base/Dockerfile --build-arg DB_BACKEND=postgres
  build_kaniko local/superset:custom images/superset/base/Dockerfile --build-arg IMAGE_PACKAGES="$SUPERSET_PACKAGES"
  build_kaniko local/postgres:custom images/postgres/Dockerfile
  echo "==> done"
  ls -la .ci-tmp/k8s-img-*.tar
  exit 0
fi

echo "==> building local/dagster:custom"
docker build -q -f images/dagster/base/Dockerfile --build-arg DB_BACKEND=postgres -t local/dagster:custom .
echo "==> building local/superset:custom"
# cryptography 46.0.5 is pinned here, not in images/superset/requirements.txt.
# That file requires >=48.0.1, and every version from 48 up dies with SIGILL
# inside the Apple Silicon Docker VM, taking `import superset` with it. The
# repo pin looks security-motivated, so lowering it is a maintainer's call;
# this local override keeps the example profile runnable on arm64 in the
# meantime and rides the Dockerfile's existing IMAGE_PACKAGES hook, which
# installs after the requirements file and therefore wins.
SUPERSET_PACKAGES="${CDS_SUPERSET_PACKAGES:-psycopg2-binary==2.9.12 cryptography==46.0.5}"
docker build -q -f images/superset/base/Dockerfile --build-arg IMAGE_PACKAGES="$SUPERSET_PACKAGES" -t local/superset:custom .
echo "==> building local/postgres:custom"
docker build -q -f images/postgres/Dockerfile -t local/postgres:custom .
echo "==> done"
docker image ls --format '{{.Repository}}:{{.Tag}}  {{.Size}}' | grep '^local/'
