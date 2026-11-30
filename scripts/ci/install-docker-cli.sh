#!/bin/sh
# Source this inside a nested-run.sh wrapper container: installs the docker
# CLI plus compose and buildx plugins (the base images don't ship them) and
# enables BuildKit (COPY --chmod in images/dagster requires it).
# usage: . scripts/ci/install-docker-cli.sh
set -e
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://download.docker.com/linux/static/stable/x86_64/docker-27.5.1.tgz | tar -xz --strip-components=1 -C /usr/local/bin docker/docker
fi
mkdir -p /usr/local/lib/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
if [ ! -x /usr/local/lib/docker/cli-plugins/docker-compose ]; then
  curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-x86_64
fi
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
if [ ! -x /usr/local/libexec/docker/cli-plugins/docker-buildx ]; then
  curl -fsSL -o /usr/local/libexec/docker/cli-plugins/docker-buildx https://github.com/docker/buildx/releases/download/v0.26.1/buildx-v0.26.1.linux-amd64
fi
chmod +x /usr/local/libexec/docker/cli-plugins/docker-buildx
export DOCKER_BUILDKIT=1
