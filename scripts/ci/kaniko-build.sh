#!/bin/sh
# kaniko-build.sh — run the kaniko executor daemonless from a Woodpecker
# step. Use with a digest-pinned step image
# `ghcr.io/osscontainertools/kaniko@sha256:...` (v1.24.0-5-debug index, the
# ghcr.io home of the executor since #1409; the mutable tag let shared
# agents run a mismatched executor whose own libs leaked into the
# unpacked base image, #1425). The debug image has a shell,
# so step commands can invoke this wrapper, which execs /kaniko/executor.
#
# Registry auth needs no volume mount: when KANIKO_DOCKER_CONFIG_JSON is set,
# it is written to /kaniko/.docker/config.json (the executor's default
# credential path, inside the step container's own filesystem). Build the
# JSON from Woodpecker secrets at step runtime, e.g.:
#   export KANIKO_DOCKER_CONFIG_JSON="$(jq -n --arg u "$REGISTRY_USER" \
#     --arg p "$REGISTRY_TOKEN" --arg r "$REGISTRY" \
#     '{auths: {($r): {auth: (($u + ":" + $p) | @base64)}}}')"
#
# All arguments are passed through to /kaniko/executor; --cache=false is
# forced (no shared cache repo on the unprivileged shared agents).
#
# usage: kaniko-build.sh --dockerfile D --context C [--destination R]...
#                       [--tar-path T] [--no-push] [--build-arg K=V]...
set -eu
if [ -n "${KANIKO_DOCKER_CONFIG_JSON:-}" ]; then
  mkdir -p /kaniko/.docker
  printf '%s' "$KANIKO_DOCKER_CONFIG_JSON" > /kaniko/.docker/config.json
  chmod 600 /kaniko/.docker/config.json
fi
exec /kaniko/executor --cache=false "$@"
