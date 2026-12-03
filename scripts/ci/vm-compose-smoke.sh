#!/bin/sh
# vm-compose-smoke.sh — run the docker-compose runtime smoke suite inside
# nested-VM node0 (booted with `nested-vm.sh up --docker`, so the guest has a
# rootful dockerd). The VM is the isolation boundary, so no host docker socket
# and no volumes trust are involved (#1379). Runs in the same step container
# that started the VMs (qemu hostfwd ports are bound to that container's
# loopback).
#
# usage: vm-compose-smoke.sh STATE_DIR
set -eu
STATE_DIR="${1:?usage: vm-compose-smoke.sh STATE_DIR}"
SSH="$(scripts/ci/nested-vm.sh node-ssh --state-dir "$STATE_DIR" --node 0)"

echo "vm-compose-smoke: waiting for ssh + dockerd on node0"
i=0
while [ "$i" -lt 60 ]; do
    if $SSH 'docker info >/dev/null 2>&1'; then break; fi
    i=$((i + 1)); sleep 5
done
$SSH 'docker info' >/dev/null

# stream the repo into the VM (skip VCS/CI scratch so the transfer stays small)
echo "vm-compose-smoke: streaming repo into the VM"
tar cz -C "$PWD" --exclude ./.git --exclude ./.ci-tmp --exclude ./.venv --exclude ./dist . \
  | $SSH 'mkdir -p /root/cds && tar xz -C /root/cds'

# forward the CDS_* runtime env + CI identity into the remote test run via an
# env file (argv passing would leak secrets into the VM's process list and
# misquote values with spaces)
mkdir -p .ci-tmp
{
    echo "CDS_RUN_DOCKER_SMOKE=1"
    echo "CDS_KEEP_DOCKER_STACK=${CDS_KEEP_DOCKER_STACK:-1}"
    for v in CDS_POSTGRES_SUPERUSER_PASSWORD CDS_ANALYTICS_DB_NAME CDS_ANALYTICS_DB_USER \
             CDS_ANALYTICS_DB_PASSWORD CDS_DAGSTER_DB_NAME CDS_DAGSTER_DB_USER CDS_DAGSTER_DB_PASSWORD \
             CDS_SUPERSET_DB_NAME CDS_SUPERSET_DB_USER CDS_SUPERSET_DB_PASSWORD CDS_SUPERSET_SECRET_KEY \
             CDS_SUPERSET_ADMIN_PASSWORD CI_PIPELINE_NUMBER CI_WORKFLOW_NAME; do
        eval "val=\${$v:-}"
        if [ -n "$val" ]; then
            case "$val" in
                *[!A-Za-z0-9._@:/-]*) echo "vm-compose-smoke: refusing to forward $v (unexpected characters)" >&2; exit 1 ;;
            esac
            printf '%s=%s\n' "$v" "$val"
        fi
    done
} > .ci-tmp/vm-smoke.env
cat .ci-tmp/vm-smoke.env | $SSH 'cat > /root/cds/.vm-smoke.env'
$SSH 'set -a; . /root/cds/.vm-smoke.env; set +a; sh /root/cds/scripts/ci/vm-smoke-remote.sh'
