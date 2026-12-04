FROM python:3.14-slim@sha256:080b4f1282edb604b21e61dfca35d1d215ed6cd1c17de27ccfc34e6fadc4ee49 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# psycopg2-binary is built from source (--no-binary below) so its C extension
# is compiled for the exact build interpreter: on some CI agents pip's
# platform detection misfires and it installs a prebuilt wheel whose extension
# suffix the interpreter cannot import, failing the import check with
# "No module named 'psycopg2._psycopg'". Building from source needs gcc, the
# libc headers and pg_config.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev libpq-dev \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY images/dbt/requirements-build.txt images/dbt/requirements.txt ./
# Uninstall pip once dependencies are installed. pip bundles its own
# internal CycloneDX SBOM (pip/_vendor/bom.cdx.json) listing its *vendored*
# build dependencies (e.g. msgpack, setuptools) at versions Trivy flags as
# vulnerable (GHSA-6v7p-g79w-8964, CVE-2025-47273), even though those
# vendored copies are never imported by dbt itself. Removing pip from the
# builder venv drops that SBOM, matching images/dagster/base/Dockerfile's
# pattern; the final stage's own base-image pip is uninstalled separately
# below, since it ships independently of the venv copied in from builder.
#
# The import check catches a resolver-satisfiable but broken combination of
# dbt-core/dbt-postgres/dbt-duckdb (e.g. an adapter's plugin entry points
# failing to load against the pinned dbt-core) at build time, since
# requirements.txt currently pins dbt-postgres/dbt-duckdb to older minors
# than dbt-core (see requirements.txt) -- neither adapter has shipped a
# release matching dbt-core's minor yet.
#
# dbt-core-experimental-parser publishes only an sdist (a download-at-install
# shim whose build backend verifies the wheel it fetches against a sha256 in
# the hash-verified sdist). Its only build requirement, packaging, is
# installed from requirements-build.txt and the build runs with
# --no-build-isolation, so pip never fetches build dependencies unhashed.
# setuptools/wheel in requirements-build.txt are the build backend for the
# psycopg2-binary sdist (Python 3.14 venvs ship pip only, no setuptools).
# --no-binary psycopg2-binary forces that sdist build; its hash is in
# requirements.txt, so --require-hashes still covers it.
RUN python -m pip install --no-cache-dir --require-hashes -r requirements-build.txt && \
    python -m pip install --no-cache-dir --no-build-isolation --require-hashes --no-binary psycopg2-binary -r requirements.txt && \
    python -c "import dbt.adapters.postgres, dbt.adapters.duckdb" && \
    python -m pip uninstall --yes pip

FROM python:3.14-slim@sha256:080b4f1282edb604b21e61dfca35d1d215ed6cd1c17de27ccfc34e6fadc4ee49

ENV HOME=/home/dbt \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DBT_PROJECT_DIR=/usr/app/dbt \
    DBT_PROFILES_DIR=/home/dbt/.dbt \
    DBT_TARGET_PATH=/usr/app/dbt_target \
    DBT_LOG_PATH=/usr/app/dbt_logs

# Pull in trixie-security fixes (e.g. libssl3t64) not yet baked into the
# pinned python:3.14-slim digest, matching images/superset/base/Dockerfile's
# apt-get upgrade pattern. libpq5 is the runtime dependency of the
# source-built psycopg2 extension (the -binary wheels bundle libpq; the
# locally compiled one links it dynamically).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends libpq5 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*


RUN groupadd --system --gid 999 dbt && \
    useradd --system --uid 999 --no-create-home --gid dbt dbt && \
    install -d -o dbt -g dbt "$HOME" "$HOME/.dbt" "$DBT_PROJECT_DIR" "$DBT_TARGET_PATH" "$DBT_LOG_PATH" && \
    python -m pip uninstall --yes pip 2>/dev/null || true

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chmod=0444 images/dbt/profiles.yml /app/profiles.yml.template
COPY --chmod=0555 images/dbt/entrypoint.sh /entrypoint.sh

USER dbt

WORKDIR $DBT_PROJECT_DIR

ENTRYPOINT ["/entrypoint.sh"]
# No CMD — DBT_COMMANDS (set via the module's compose environment) drives
# what runs; see entrypoint.sh.
