#!/bin/sh
# Run inside a Woodpecker step container (which has the docker socket).
# Prints two fields: the daemon-side host path of THIS workflow's workspace
# volume and the in-container mount destination, e.g.
#   /var/lib/docker/volumes/wp_01ABC_default/_data /woodpecker
# Woodpecker 3.x mounts the workspace volume at /woodpecker (the clone lives
# at /woodpecker/src/<host>/<owner>/<repo> inside it); older versions mounted
# it at /woodpecker/src. Because each workflow gets its own volume, the
# daemon-side path is unique per workflow: nested docker binds that use it
# never resolve into another parallel workflow's workspace.
set -e
src=""
dest=""
if command -v docker >/dev/null 2>&1; then
  for d in /woodpecker /woodpecker/src; do
    s="$(docker inspect "$(hostname)" --format "{{range .Mounts}}{{if eq .Destination \"$d\"}}{{.Source}}{{end}}{{end}}" 2>/dev/null || true)"
    if [ -n "$s" ]; then
      src="$s"
      dest="$d"
      break
    fi
  done
fi
if [ -z "$src" ]; then
  # mountinfo: ID parent major:minor root mountpoint opts... - fstype source ...
  # For docker volume binds the root field carries the full daemon-side path
  # (<docker-root>/volumes/<vol>/_data); the source field is just the device.
  line="$(awk '$5=="/woodpecker" || $5=="/woodpecker/src" {print; exit}' /proc/self/mountinfo 2>/dev/null || true)"
  if [ -n "$line" ]; then
    dest="$(echo "$line" | awk '{print $5}')"
    root="$(echo "$line" | awk '{print $4}')"
    case "$root" in
      */volumes/*/_data) src="$root" ;;
      *)
        src="$(echo "$line" | awk '{for (i=1; i<=NF; i++) if ($i=="-") {print $(i+2); exit}}')"
        ;;
    esac
  fi
fi
if [ -z "$src" ]; then
  echo "nested-workspace-prefix: cannot determine workspace volume source" >&2
  exit 1
fi
echo "$src $dest"
