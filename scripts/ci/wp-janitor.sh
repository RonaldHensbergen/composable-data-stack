#!/bin/sh
# wp-janitor.sh — reap leftovers left on a self-hosted Woodpecker docker=true
# agent host after finished or killed pipelines (see docs/ci-codeberg.md,
# "Self-hosted docker=true agents" > "Host janitor").
#
# Killed/cancelled workflows skip their in-pipeline cleanup steps, so step
# containers (label wp_uuid), compose proof stacks (label
# com.docker.compose.project), their workspace volumes (wp_*_default) and the
# per-workflow /woodpecker/w symlinks of removed volumes accumulate.
#
# Dry-run by default: prints what would be removed. --apply executes.
# Never touches running containers, the wp-agent container, volumes referenced
# by any container, or anything younger than --grace (default 60 minutes).
#
# With --log-dir DIR the logs of every reaped container are archived first
# (docker logs --timestamps into DIR/<name>-<created>.log) and archived logs
# older than --log-grace days (default 7) are pruned. Point --log-dir at a
# dedicated directory; only its direct *.log children are managed.
#
# usage: wp-janitor.sh [--apply] [--grace MINUTES] [--link-dir /woodpecker/w]
#                      [--log-dir /var/log/wp-janitor] [--log-grace DAYS]
#                      [--docker /usr/bin/docker] [--prune-unused-images]
#        --grace takes bare minutes ("60") or with a trailing "m" ("60m")
#        --log-grace takes bare days ("7") or with a trailing "d" ("7d")
# exit:  0 ok (also when docker is missing, with a logged error — fail-soft for cron)
#        2 usage error
set -u

APPLY=0
GRACE=60
LINK_DIR=""
LOG_DIR=""
LOG_GRACE=7
DOCKER="${DOCKER:-docker}"
PRUNE_UNUSED_IMAGES=0
INCLUDE_ALL_COMPOSE=0
REAPED_PROJECTS=""

usage() {
    # print the header comment (everything after line 1 up to "set -u")
    awk 'NR > 1 { if ($0 ~ /^set -u/) exit; print }' "$0" >&2
    exit 2
}

while [ $# -gt 0 ]; do
    case "$1" in
        --apply) APPLY=1 ;;
        --grace) GRACE="${2:?--grace needs a value}"; shift ;;
        --link-dir) LINK_DIR="${2:?--link-dir needs a value}"; shift ;;
        --log-dir) LOG_DIR="${2:?--log-dir needs a value}"; shift ;;
        --log-grace) LOG_GRACE="${2:?--log-grace needs a value}"; shift ;;
        --docker) DOCKER="${2:?--docker needs a value}"; shift ;;
        --prune-unused-images) PRUNE_UNUSED_IMAGES=1 ;;
        --include-all-compose) INCLUDE_ALL_COMPOSE=1 ;;
        -h|--help) usage ;;
        *) echo "wp-janitor: unknown argument: $1" >&2; usage ;;
    esac
    shift
done

# Accept both "60" and "60m" (the docs cron example uses "60m"); a trailing
# "m" would otherwise abort dash's arithmetic with "Illegal number: 60m".
GRACE_RAW="$GRACE"
GRACE="${GRACE%[mM]}"
case "$GRACE" in
    ''|*[!0-9]*) echo "wp-janitor: --grace must be a number of minutes, got '$GRACE_RAW'" >&2; usage ;;
esac
# strip leading zeros: dash arithmetic treats them as octal ("08" aborts,
# "010" would silently mean 8 minutes)
GRACE="$(printf '%s' "$GRACE" | sed 's/^0*//')"
[ -n "$GRACE" ] || GRACE=0

if [ -n "$LINK_DIR" ]; then
    # resolve symlinks so the rm -rf in the link-reaping loop can never
    # escape through a symlinked --link-dir, and refuse "/" outright
    LINK_DIR="$(readlink -f -- "$LINK_DIR" 2>/dev/null || printf '%s' "$LINK_DIR")"
    if [ -z "$LINK_DIR" ] || [ "$LINK_DIR" = "/" ]; then
        echo "wp-janitor: refusing unsafe --link-dir '$LINK_DIR'" >&2; usage
    fi
fi

if [ -n "$LOG_DIR" ]; then
    # same symlink resolution as --link-dir: the log-pruning loop must never
    # escape through a symlinked --log-dir, and "/" would prune every *.log
    # on the host
    LOG_DIR="$(readlink -f -- "$LOG_DIR" 2>/dev/null || printf '%s' "$LOG_DIR")"
    if [ -z "$LOG_DIR" ] || [ "$LOG_DIR" = "/" ]; then
        echo "wp-janitor: refusing unsafe --log-dir '$LOG_DIR'" >&2; usage
    fi
fi

# --log-grace: bare days ("7") or with a trailing "d" ("7d"); validated
# numeric with leading zeros stripped, same as --grace (dash octal trap)
LOG_GRACE_RAW="$LOG_GRACE"
LOG_GRACE="${LOG_GRACE%[dD]}"
case "$LOG_GRACE" in
    ''|*[!0-9]*) echo "wp-janitor: --log-grace must be a number of days, got '$LOG_GRACE_RAW'" >&2; usage ;;
esac
LOG_GRACE="$(printf '%s' "$LOG_GRACE" | sed 's/^0*//')"
[ -n "$LOG_GRACE" ] || LOG_GRACE=0

NOW="$(date +%s)"
CUTOFF=$((NOW - GRACE * 60))
REMOVED=0
SKIPPED=0

log() { printf '%s\n' "$*"; }

# action <description> <verb> <args...>: print in dry-run, execute with --apply.
action() {
    desc="$1"; verb="$2"; shift 2
    if [ "$APPLY" -eq 1 ]; then
        log "removed: $verb $* ($desc)"
        "$DOCKER" "$verb" "$@" || log "WARN: $verb $* failed ($desc)"
    else
        log "[dry-run] would $verb $* ($desc)"
    fi
    REMOVED=$((REMOVED + 1))
}

# epoch_of <rfc3339 timestamp> — empty/unparseable prints nothing.
epoch_of() {
    date -d "$1" +%s 2>/dev/null || true
}

# older_than_cutoff <rfc3339 timestamp> — true when the timestamp is set and
# older than the cutoff.
older_than_cutoff() {
    ep="$(epoch_of "$1")"
    [ -n "$ep" ] && [ "$ep" -lt "$CUTOFF" ]
}

# archive_logs <id> <name> <created> — with --log-dir, dump the container's
# logs (timestamped) into LOG_DIR before it is removed; no-op without
# --log-dir. Dry-run only announces. Never fails the run: a container whose
# logs cannot be read is still reaped.
archive_logs() {
    [ -n "$LOG_DIR" ] || return 0
    al_id="$1"; al_name="$2"; al_created="$3"
    al_base="$(printf '%s' "${al_name#/}" | tr '/\\ ' '___')"
    al_ep="$(epoch_of "$al_created")"
    [ -n "$al_ep" ] || al_ep=unknown
    al_file="$LOG_DIR/${al_base}-${al_ep}.log"
    if [ "$APPLY" -eq 1 ]; then
        if ! mkdir -p -- "$LOG_DIR" 2>/dev/null; then
            log "WARN: cannot create log dir $LOG_DIR; logs of $al_name not archived"
            return 0
        fi
        if "$DOCKER" logs --timestamps "$al_id" >"$al_file" 2>&1; then
            log "archived: logs of $al_name -> $al_file"
        else
            log "WARN: docker logs $al_id failed; logs of $al_name not archived"
            rm -f -- "$al_file"
        fi
    else
        log "[dry-run] would archive logs of $al_name to $al_file"
    fi
}

if ! "$DOCKER" version >/dev/null 2>&1; then
    log "wp-janitor: docker CLI not usable ('$DOCKER version' failed); nothing done"
    exit 0
fi

log "wp-janitor: mode=$([ "$APPLY" -eq 1 ] && echo apply || echo dry-run) grace=${GRACE}m cutoff=$(date -d "@$CUTOFF" '+%Y-%m-%dT%H:%M:%S')"

# --- 1. stopped Woodpecker step/sibling containers (label wp_uuid) ---------
wp_ids="$("$DOCKER" ps -aq --filter status=exited --filter status=created --filter label=wp_uuid 2>/dev/null || true)"
for id in $wp_ids; do
    created="$("$DOCKER" inspect -f '{{.Created}}' "$id" 2>/dev/null || true)"
    name="$("$DOCKER" inspect -f '{{.Name}}' "$id" 2>/dev/null || true)"
    if older_than_cutoff "$created"; then
        archive_logs "$id" "$name" "$created"
        action "stopped woodpecker container $name created $created" rm "$id"
    else
        SKIPPED=$((SKIPPED + 1))
    fi
done

# --- 2. exited compose containers of CI-owned projects with no running member
# A compose container is CI-owned only when its config_files label points into
# the Woodpecker workspace (/woodpecker/...); manually started stacks on the
# agent host (e.g. /home/...) are never touched.
compose_ids="$("$DOCKER" ps -aq --filter status=exited --filter label=com.docker.compose.project 2>/dev/null || true)"
for id in $compose_ids; do
    created="$("$DOCKER" inspect -f '{{.Created}}' "$id" 2>/dev/null || true)"
    name="$("$DOCKER" inspect -f '{{.Name}}' "$id" 2>/dev/null || true)"
    labels="$("$DOCKER" inspect -f '{{json .Config.Labels}}' "$id" 2>/dev/null || true)"
    project="$(printf '%s' "$labels" | grep -o '"com.docker.compose.project":"[^"]*"' | head -1 | cut -d'"' -f4)"
    [ -n "$project" ] || continue
    cfg="$(printf '%s' "$labels" | grep -o '"com.docker.compose.project.config_files":"[^"]*"' | head -1 | cut -d'"' -f4)"
    case "$cfg" in
        */woodpecker/*) ;;
        *) SKIPPED=$((SKIPPED + 1)); continue ;;  # not CI-owned
    esac
    running="$("$DOCKER" ps -q --filter label=com.docker.compose.project="$project" 2>/dev/null || true)"
    if [ -n "$running" ]; then
        SKIPPED=$((SKIPPED + 1))
        continue
    fi
    if older_than_cutoff "$created"; then
        archive_logs "$id" "$name" "$created"
        action "exited CI compose container of project $project created $created" rm "$id"
        REAPED_PROJECTS="$REAPED_PROJECTS $project"
    else
        SKIPPED=$((SKIPPED + 1))
    fi
done

# --- 3. unreferenced wp_/compose volumes older than the grace period ---------
for vol in $("$DOCKER" volume ls -q 2>/dev/null || true); do
    case "$vol" in
        wp_*|woodpecker-agent-config) ;;
        *)
            vlabels="$("$DOCKER" volume inspect -f '{{json .Labels}}' "$vol" 2>/dev/null || true)"
            vproj="$(printf '%s' "$vlabels" | grep -o '"com.docker.compose.project":"[^"]*"' | head -1 | cut -d'"' -f4)"
            [ -n "$vproj" ] || continue
            if [ "$INCLUDE_ALL_COMPOSE" -eq 0 ]; then
                # only reap volumes of projects whose CI containers were reaped
                # this run (containers carry the /woodpecker/ origin marker;
                # volumes do not) — manual stacks are never touched
                case " $REAPED_PROJECTS " in *" $vproj "*) ;; *) continue ;; esac
            fi ;;
    esac
    [ "$vol" = "woodpecker-agent-config" ] && continue
    refs="$("$DOCKER" ps -aq --filter volume="$vol" 2>/dev/null || true)"
    [ -n "$refs" ] && { SKIPPED=$((SKIPPED + 1)); continue; }
    created="$("$DOCKER" volume inspect -f '{{.CreatedAt}}' "$vol" 2>/dev/null || true)"
    if [ -z "$created" ] || [ "$created" = "<no value>" ]; then
        # fall back to the /woodpecker/w symlink mtime when the watcher runs
        if [ -n "$LINK_DIR" ] && [ -e "$LINK_DIR/$vol" ]; then
            created="$(date -d "@$(stat -c %Y "$LINK_DIR/$vol" 2>/dev/null)" '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || true)"
        fi
    fi
    if [ -z "$created" ]; then
        SKIPPED=$((SKIPPED + 1))  # no reliable age: keep it
        continue
    fi
    if older_than_cutoff "$created"; then
        action "unreferenced volume $vol created $created" volume rm "$vol"
    else
        SKIPPED=$((SKIPPED + 1))
    fi
done

# --- 4. stale per-workflow workspace links (target volume already gone) ------
if [ -n "$LINK_DIR" ] && [ -d "$LINK_DIR" ]; then
    for link in "$LINK_DIR"/*; do
        [ -e "$link" ] || [ -L "$link" ] || continue
        vol="$(basename "$link")"
        "$DOCKER" volume inspect "$vol" >/dev/null 2>&1 && continue
        mtime="$(stat -c %Y "$link" 2>/dev/null || true)"
        [ -n "$mtime" ] || continue
        if [ "$mtime" -lt "$CUTOFF" ]; then
            # rm -rf: entries here can be stale symlinks OR directories left
            # behind on rootless hosts; both are reaped. Scoped to LINK_DIR
            # because we only iterate its direct children, and rm never
            # follows symlinks, so link targets outside LINK_DIR are safe.
            if [ "$APPLY" -eq 1 ]; then
                rm -rf -- "$link" && log "removed: link $link (volume $vol gone)" \
                    || log "WARN: rm -rf $link failed (volume $vol gone)"
            else
                log "[dry-run] would rm -rf link $link (volume $vol gone)"
            fi
            REMOVED=$((REMOVED + 1))
        else
            SKIPPED=$((SKIPPED + 1))
        fi
    done
fi

# --- 5. archived container logs older than --log-grace (default 7 days) -----
# Only direct *.log children of the resolved --log-dir are managed; point it
# at a dedicated directory (e.g. /var/log/wp-janitor).
if [ -n "$LOG_DIR" ] && [ -d "$LOG_DIR" ]; then
    LOG_CUTOFF=$((NOW - LOG_GRACE * 86400))
    for lf in "$LOG_DIR"/*.log; do
        [ -e "$lf" ] || continue
        lmtime="$(stat -c %Y -- "$lf" 2>/dev/null || true)"
        [ -n "$lmtime" ] || { SKIPPED=$((SKIPPED + 1)); continue; }
        if [ "$lmtime" -lt "$LOG_CUTOFF" ]; then
            if [ "$APPLY" -eq 1 ]; then
                rm -f -- "$lf" && log "removed: archived log $lf (older than ${LOG_GRACE}d)" \
                    || log "WARN: rm -f $lf failed"
            else
                log "[dry-run] would rm -f $lf (archived log older than ${LOG_GRACE}d)"
            fi
            REMOVED=$((REMOVED + 1))
        else
            SKIPPED=$((SKIPPED + 1))
        fi
    done
fi

# --- 6. dangling images, and build cache older than the grace period ---------
dangling="$("$DOCKER" image ls -q -f dangling=true 2>/dev/null || true)"
count=0
for img in $dangling; do count=$((count + 1)); done
if [ "$count" -gt 0 ]; then
    if [ "$APPLY" -eq 1 ]; then
        "$DOCKER" image prune -f >/dev/null 2>&1 && log "removed: $count dangling image(s)" || log "WARN: image prune failed"
    else
        log "[dry-run] would prune $count dangling image(s)"
    fi
    REMOVED=$((REMOVED + count))
fi
if [ "$PRUNE_UNUSED_IMAGES" -eq 1 ]; then
    if [ "$APPLY" -eq 1 ]; then
        "$DOCKER" image prune -a --filter "until=${GRACE}m" >/dev/null 2>&1 && log "removed: unused images older than ${GRACE}m" || log "WARN: image prune -a failed"
    else
        log "[dry-run] would prune unused images older than ${GRACE}m (image prune -a --filter until=${GRACE}m)"
    fi
fi
if [ "$APPLY" -eq 1 ]; then
    "$DOCKER" builder prune --filter "until=${GRACE}m" >/dev/null 2>&1 && log "pruned: build cache older than ${GRACE}m" || log "WARN: builder prune failed"
else
    log "[dry-run] would prune build cache older than ${GRACE}m (builder prune --filter until=${GRACE}m)"
fi

log "wp-janitor: done — $REMOVED item(s) $([ "$APPLY" -eq 1 ] && echo removed || echo to remove), $SKIPPED kept (grace ${GRACE}m)"
exit 0
