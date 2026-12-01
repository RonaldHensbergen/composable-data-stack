#!/usr/bin/env bash
# Install fj (forgejo-cli) for a Woodpecker step and write its keys.json into
# the shared workspace (.ci-fj/, picked up via XDG_DATA_HOME by
# .forgejo/lib/api.sh). fj and a static jq are also installed into
# .ci-fj/bin/ in the workspace, because Woodpecker runs each step in a fresh
# container and only the workspace persists; api.sh puts .ci-fj/bin on PATH.
# Run once per pipeline, before any step that sources
# .forgejo/lib/api.sh or calls fj:
#
#   steps:
#     - name: setup-fj
#       image: alpine:3.21
#       environment:
#         FORGEJO_TOKEN: { from_secret: codeberg_token }
#       commands:
#         - bash .forgejo/lib/setup-fj.sh
#
# Required env: FORGEJO_TOKEN (Woodpecker secret `codeberg_token`).
# Optional: FORGEJO_HOST (default https://codeberg.org), FJ_VERSION
# (default v0.7.0), FORGEJO_REPOSITORY (defaults to $CI_REPO_OWNER/$CI_REPO_NAME).
set -euo pipefail

FJ_VERSION="${FJ_VERSION:-v0.7.0}"
FORGEJO_HOST="${FORGEJO_HOST:-https://codeberg.org}"
: "${FORGEJO_TOKEN:?FORGEJO_TOKEN (Woodpecker secret codeberg_token) is required}"
export FORGEJO_API_URL="${FORGEJO_API_URL:-${FORGEJO_HOST}/api/v1}"
export FORGEJO_REPOSITORY="${FORGEJO_REPOSITORY:-${CI_REPO_OWNER:?}/${CI_REPO_NAME:?}}"
export FJ_FALLBACK_HOST="$FORGEJO_HOST"

arch="$(uname -m)"
case "$arch" in
  x86_64)  fj_arch="x86_64"  jq_arch="amd64" ;;
  aarch64) fj_arch="aarch64" jq_arch="arm64" ;;
  *) echo "setup-fj: unsupported arch $arch" >&2; exit 1 ;;
esac

# Pinned SHA-256 of the release tarballs, keyed by FJ_VERSION and arch. The
# release tag is mutable, so the download is only trusted after this check
# (fails closed under `set -euo pipefail` on mismatch). When FJ_VERSION is
# bumped (e.g. via Renovate), refresh the hashes by downloading both
# forgejo-cli-<arch>-linux.tar.gz assets from the new release and recording
# their sha256 here.
case "$FJ_VERSION" in
  v0.7.0)
    case "$fj_arch" in
      x86_64)  FJ_SHA256="6803c12eed17bfadb40ba95da2a6ab58f9b4a7dc10eabfe3512fce7e2fe6216f" ;;
      aarch64) FJ_SHA256="198987908e194704b4a350119596547bc95cd9b6518024d6d02c26f061cfce83" ;;
    esac
    ;;
  *) echo "setup-fj: no pinned SHA-256 for FJ_VERSION $FJ_VERSION" >&2; exit 1 ;;
esac

curl -fsSL "https://codeberg.org/forgejo-contrib/forgejo-cli/releases/download/${FJ_VERSION}/forgejo-cli-${fj_arch}-linux.tar.gz" -o /tmp/fj.tar.gz
echo "$FJ_SHA256  /tmp/fj.tar.gz" | sha256sum -c -
tar -xzf /tmp/fj.tar.gz -C /tmp
# /usr/local/bin only helps within this step; the workspace copy below is
# what later steps see. Tolerate a non-writable /usr/local/bin.
install -m 0755 /tmp/fj /usr/local/bin/fj 2>/dev/null \
  || echo "setup-fj: /usr/local/bin not writable; using workspace bin only" >&2

# Woodpecker runs every step in a fresh container: only the workspace is
# shared between steps. So besides /usr/local/bin (same-step use), install
# fj and a static jq into the workspace bin dir; .forgejo/lib/api.sh prepends
# that dir to PATH in every later step that sources it.
export XDG_DATA_HOME="${XDG_DATA_HOME:-$PWD/.ci-fj}"
bin_dir="$XDG_DATA_HOME/bin"
mkdir -p "$bin_dir"
export PATH="$bin_dir:$PATH"
install -m 0755 /tmp/fj "$bin_dir/fj"

if [ ! -x "$bin_dir/jq" ]; then
  if curl -fsSL "https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-${jq_arch}" -o "$bin_dir/jq"; then
    chmod 0755 "$bin_dir/jq"
  elif command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq && apt-get install -y -qq jq
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache jq
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q jq
  else
    echo "setup-fj: jq is required but no download/package manager worked" >&2; exit 1
  fi
fi

host="${FORGEJO_HOST#https://}"; host="${FORGEJO_HOST#http://}"; host="${host%%/*}"
mkdir -p "$XDG_DATA_HOME/forgejo-cli"
jq -n --arg h "$host" --arg u "${FORGEJO_USER:-$CI_REPO_OWNER}" --arg t "$FORGEJO_TOKEN" \
  '{hosts: {($h): {type: "Application", name: $u, token: $t}}, aliases: {}, default_ssh: []}' \
  > "$XDG_DATA_HOME/forgejo-cli/keys.json"
chmod 600 "$XDG_DATA_HOME/forgejo-cli/keys.json"

fj whoami || echo "setup-fj: warning: fj whoami failed (token may lack the user scope); API calls still work" >&2
