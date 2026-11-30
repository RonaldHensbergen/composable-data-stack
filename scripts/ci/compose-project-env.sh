#!/bin/sh
# Source this at the top of any step that runs docker compose against the
# host daemon: derives a per-pipeline compose project identity from
# CI_PIPELINE_NUMBER so parallel docker=true workflows on one agent never
# collide on container/volume/network names.
#   COMPOSE_PROJECT_SUFFIX  appended to the tests' fixed -p project names
#   COMPOSE_PROJECT_NAME    used by compose automatically when no -p is given
#                           (e.g. `cds up`); forwarded into nested-run.sh
#                           siblings via the env-file there.
# Must run at step runtime (not via workflow `variables:`): envsubst empties
# single-$ refs at parse time and empty variables are filtered out entirely.
: "${CI_PIPELINE_NUMBER:?CI_PIPELINE_NUMBER not set}"
export CDS_CI=1
export COMPOSE_PROJECT_SUFFIX="-p${CI_PIPELINE_NUMBER}"
export COMPOSE_PROJECT_NAME="cds-p${CI_PIPELINE_NUMBER}"

# Per-pipeline host-publish ports: the stack profile renders
# 127.0.0.1:${CDS_*_PORT}:... placeholders, which compose resolves from this
# environment at up time, so parallel pipelines never fight over 5432/3000/
# 6379/8088. Ranges stay clear of the k3d branch-derived ports (20000+).
_off=$(( CI_PIPELINE_NUMBER % 50 ))
export CDS_POSTGRES_PORT=$(( 15432 + _off ))
export CDS_KEYDB_PORT=$(( 16379 + _off ))
export CDS_DAGSTER_WEB_PORT=$(( 13000 + _off ))
export CDS_SUPERSET_WEB_PORT=$(( 18088 + _off ))
export CDS_GARAGE_PORT=$(( 13901 + _off ))
export CDS_OBS_INGEST_PORT=$(( 18686 + _off ))
export CDS_OBS_OTLP_PORT=$(( 14318 + _off ))
export CDS_OBS_HEALTH_PORT=$(( 13133 + _off ))
