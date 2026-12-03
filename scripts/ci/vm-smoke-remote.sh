#!/bin/sh
# vm-smoke-remote.sh — runs INSIDE nested-VM node0 (invoked over ssh by
# scripts/ci/vm-compose-smoke.sh). Installs the project with a Python 3.14+
# interpreter (uv standalone build, the noble image ships 3.12) and runs the
# compose runtime smoke suite against the in-VM dockerd. Expects CDS_* runtime
# env and CDS_RUN_DOCKER_SMOKE=1 to be set by the caller.
set -eu
cd /root/cds
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python --quiet .
# per-(pipeline, workflow) compose project + host ports (same derivation the
# old socket-based pipelines used; inside the VM it is only needed so the ci
# environment overlay's ${CDS_*_PORT} placeholders resolve)
. scripts/ci/compose-project-env.sh
docker info >/dev/null
.venv/bin/python -m unittest \
  tests.test_compose_runtime_smoke \
  tests.test_compose_profile_lifecycle_smoke \
  tests.test_vault_init_db_runtime \
  tests.test_postgres_backup_restore_runtime \
  tests.test_restic_backup_restore_runtime \
  tests.test_object_storage_backup_runtime \
  tests.test_observability_runtime_smoke -v
