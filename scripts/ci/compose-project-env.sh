#!/bin/sh
# Source this at the top of any step that runs docker compose against the
# host daemon: derives a per-(pipeline, workflow) compose project identity
# from CI_PIPELINE_NUMBER + CI_WORKFLOW_NAME so parallel docker=true workflows
# on one agent never collide on container/volume/network names. The workflow
# part matters: one push pipeline can trigger several docker=true workflows at
# once (e.g. docker-smoke-test + package-smoke + mvp-proof-runtime), and they
# would otherwise share the same project name and host ports.
#   COMPOSE_PROJECT_SUFFIX  appended to the tests' fixed -p project names
#   COMPOSE_PROJECT_NAME    used by compose automatically when no -p is given
#                           (e.g. `cds up`); forwarded into nested-run.sh
#                           siblings via the env-file there.
# Must run at step runtime (not via workflow `variables:`): envsubst empties
# single-$ refs at parse time and empty variables are filtered out entirely.
: "${CI_PIPELINE_NUMBER:?CI_PIPELINE_NUMBER not set}"
export CDS_CI=1
_wf="${CI_WORKFLOW_NAME:-local}"
_wftag="$(printf '%s' "$_wf" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | cut -c1-16)"
export COMPOSE_PROJECT_SUFFIX="-p${CI_PIPELINE_NUMBER}-${_wftag}"
export COMPOSE_PROJECT_NAME="cds-p${CI_PIPELINE_NUMBER}-${_wftag}"

# Per-(pipeline, workflow) host-publish ports: the stack profile renders
# 127.0.0.1:${CDS_*_PORT}:... placeholders, which compose resolves from this
# environment at up time, so parallel stacks never fight over 5432/3000/
# 6379/8088. The base ports are spaced >=100 apart and each service hashes the
# (pipeline, workflow) pair into its own 100-wide band; all bands stay clear of
# the k3d branch-derived ports (20000+).
_seed="$(printf '%s' "p${CI_PIPELINE_NUMBER}-${_wf}" | cksum | cut -d' ' -f1)"
_off=$(( _seed % 100 ))
export CDS_POSTGRES_PORT=$(( 15432 + _off ))
export CDS_KEYDB_PORT=$(( 16379 + _off ))
export CDS_DAGSTER_WEB_PORT=$(( 13000 + _off ))
export CDS_SUPERSET_WEB_PORT=$(( 18088 + _off ))
export CDS_GARAGE_PORT=$(( 13901 + _off ))
export CDS_OBS_INGEST_PORT=$(( 18686 + _off ))
export CDS_OBS_OTLP_PORT=$(( 14318 + _off ))
export CDS_OBS_HEALTH_PORT=$(( 13133 + _off ))
