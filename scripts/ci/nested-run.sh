#!/bin/sh
# Run a command inside a --network host sibling container with THIS step's
# workspace volume mounted at its daemon-side host path (printed by
# scripts/ci/nested-workspace-prefix.sh, unique per workflow).
# Two reasons:
#  - host-published 127.0.0.1 ports (probed by the runtime smoke tests and
#    k8s e2e) are only reachable from host-network containers;
#  - the docker daemon resolves bind sources in the HOST mount namespace, so
#    absolute workspace paths handed to it (compose project dir, build
#    contexts, -v binds) must be host-valid: the volume's real path is, while
#    the in-container /woodpecker/src/... path would not match any host file
#    and race under parallel workflows.
# The sibling therefore mounts the volume at the SAME host path and runs
# with -w at the translated working directory; $NESTED_WORK carries that
# path to inner scripts. CDS_* env vars are forwarded via an env-file.
# Requires the docker socket.
#
# usage: nested-run.sh <image> <command...>   (run from anywhere in the workspace)
set -e
here="$(cd "$(dirname "$0")" && pwd)"
prefix_out="$("$here/nested-workspace-prefix.sh")"
host_src="${prefix_out%% *}"
dest="${prefix_out#* }"
case "$PWD" in
  "$dest"|"$dest"/*) work="$host_src${PWD#"$dest"}" ;;
  *) work="$PWD" ;;
esac
mkdir -p .ci-tmp
env | grep -E '^(CDS_|COMPOSE_PROJECT)' > .ci-tmp/cds.env 2>/dev/null || : > .ci-tmp/cds.env
exec docker run --rm --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$host_src:$host_src" \
  -w "$work" \
  -e NESTED_WORK="$work" \
  --env-file .ci-tmp/cds.env \
  "$@"
