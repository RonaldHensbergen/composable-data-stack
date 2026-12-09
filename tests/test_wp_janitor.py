"""Tests for scripts/ci/wp-janitor.sh (host janitor for self-hosted Woodpecker
docker=true agents). The docker CLI is stubbed so the tests are deterministic
and never touch a real daemon. Linux only: the script relies on GNU
coreutils (`date -d`, `stat -c %Y`) that BSD/macOS and Windows lack."""

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
JANITOR = REPO_ROOT / "scripts" / "ci" / "wp-janitor.sh"

DOCKER_STUB = r"""#!/bin/sh
# Stub docker CLI. State lives in $STUB_STATE; destructive calls are appended
# to $STUB_STATE/calls.log.
S="$STUB_STATE"
log_call() { echo "$*" >> "$S/calls.log"; }

match_filters() {
    # $1 = container id; remaining args are --filter values already collected.
    # Multiple status= filters OR together (docker semantics); label/volume AND.
    id="$1"; shift
    st="$(cat "$S/containers/$id.status")"
    statuses=""
    for f in "$@"; do
        case "$f" in
            status=*) statuses="$statuses ${f#status=}" ;;
        esac
    done
    if [ -n "$statuses" ]; then
        ok=0
        for want in $statuses; do [ "$st" = "$want" ] && ok=1; done
        [ "$ok" = 1 ] || return 1
    fi
    for f in "$@"; do
        case "$f" in
            status=*) ;;
            label=*)
                rest="${f#label=}"
                case "$rest" in
                    *=*) grep -qF "\"${rest%%=*}\":\"${rest#*=}\"" "$S/containers/$id.labels" || return 1 ;;
                    *) grep -qF "\"$rest\"" "$S/containers/$id.labels" || return 1 ;;
                esac ;;
            volume=*)
                grep -qw "${f#volume=}" "$S/containers/$id.volumes" 2>/dev/null || return 1 ;;
        esac
    done
    return 0
}

case "$1" in
    version)
        echo "Docker version 27.5.1, build stub"
        exit 0 ;;
    ps)
        shift
        filters=""
        all=0
        while [ $# -gt 0 ]; do
            case "$1" in
                -aq|-a) all=1 ;;
                --filter) filters="$filters $2"; shift ;;
            esac
            shift
        done
        for f in "$S"/containers/*.status; do
            [ -e "$f" ] || continue
            id="$(basename "$f" .status)"
            # without -a, docker ps lists running containers only
            if [ "$all" = 0 ] && [ "$(cat "$f")" != "running" ]; then continue; fi
            # shellcheck disable=SC2086
            match_filters "$id" $filters && echo "$id"
        done
        exit 0 ;;
    inspect)
        fmt="$3"; target="$4"
        case "$fmt" in
            '{{.Created}}') cat "$S/containers/$target.created" ;;
            '{{.Name}}') cat "$S/containers/$target.name" ;;
            '{{json .Config.Labels}}') cat "$S/containers/$target.labels" ;;
            *) echo "stub: unsupported inspect format $fmt" >&2; exit 1 ;;
        esac
        exit 0 ;;
    logs)
        shift
        lid=""
        while [ $# -gt 0 ]; do
            case "$1" in
                --timestamps|-t) ;;
                *) lid="$1" ;;
            esac
            shift
        done
        log_call "logs $lid"
        cat "$S/containers/$lid.logs" 2>/dev/null || echo "stub logs of $lid"
        exit 0 ;;
    rm)
        shift
        log_call "rm $*"
        id="$1"
        rm -f "$S/containers/$id.status" "$S/containers/$id.created" "$S/containers/$id.name" "$S/containers/$id.labels" "$S/containers/$id.volumes"
        exit 0 ;;
    volume)
        shift
        case "$1" in
            ls)
                for f in "$S"/volumes/*.labels; do
                    [ -e "$f" ] || continue
                    basename "$f" .labels
                done
                exit 0 ;;
            inspect)
                if [ $# -ge 3 ] && [ "$2" = "-f" ]; then
                    vol="$4"
                    case "$3" in
                        '{{.CreatedAt}}') cat "$S/volumes/$vol.createdat" 2>/dev/null || echo "<no value>" ;;
                        '{{json .Labels}}') cat "$S/volumes/$vol.labels" 2>/dev/null || echo "map[]" ;;
                    esac
                    exit 0
                fi
                vol="$2"
                [ -f "$S/volumes/$vol.labels" ] && exit 0 || exit 1 ;;
            rm)
                shift
                log_call "volume rm $*"
                vol="$1"
                rm -f "$S/volumes/$vol.labels" "$S/volumes/$vol.createdat"
                exit 0 ;;
        esac
        exit 0 ;;
    image)
        shift
        case "$1" in
            ls) cat "$S/images.dangling" 2>/dev/null; exit 0 ;;
            prune) shift; log_call "image prune $*"; exit 0 ;;
        esac
        exit 0 ;;
    builder)
        shift
        case "$1" in
            prune) shift; log_call "builder prune $*"; exit 0 ;;
        esac
        exit 0 ;;
    *)
        echo "stub: unsupported command $*" >&2
        exit 1 ;;
esac
"""


def ts(minutes_ago: float) -> str:
    dt = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000000+00:00")


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "wp-janitor.sh is a Linux agent-host janitor (POSIX sh + GNU date/stat; "
    "symlink mtimes via os.utime follow_symlinks=False) — covered by the "
    "linux CI leg (issue #1410)",
)
class WpJanitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "state"
        (self.state / "containers").mkdir(parents=True)
        (self.state / "volumes").mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        stub = self.bin / "docker"
        stub.write_text(DOCKER_STUB)
        stub.chmod(0o755)
        self.link_dir = root / "w"
        self.link_dir.mkdir()
        self._scenario()

    def _add_container(self, cid, status, created, name, labels, volumes=""):
        cdir = self.state / "containers"
        (cdir / f"{cid}.status").write_text(status)
        (cdir / f"{cid}.created").write_text(created)
        (cdir / f"{cid}.name").write_text(name)
        (cdir / f"{cid}.labels").write_text(labels)
        (cdir / f"{cid}.volumes").write_text(volumes)
        (cdir / f"{cid}.logs").write_text(f"stub log line for {name}\n")

    def _add_volume(self, name, created, labels):
        vdir = self.state / "volumes"
        (vdir / f"{name}.labels").write_text(labels)
        (vdir / f"{name}.createdat").write_text(created)

    def _scenario(self):
        old, young = ts(120), ts(10)
        # old exited woodpecker step container -> reaped
        self._add_container("c_old_wp", "exited", old, "/wp_old",
                            '{"wp_uuid":"aaa","wp_step":"smoke-test"}')
        # young exited woodpecker container -> kept (grace)
        self._add_container("c_young_wp", "exited", young, "/wp_young",
                            '{"wp_uuid":"bbb","wp_step":"test"}')
        # running woodpecker container -> never touched, holds its volume
        self._add_container("c_running_wp", "running", old, "/wp_run",
                            '{"wp_uuid":"ccc"}', volumes="wp_busy_default")
        # the agent itself -> never touched
        self._add_container("wp-agent", "running", old, "/wp-agent",
                            '{"org.opencontainers.image.version":"3.20.1"}')
        # exited compose container, project fully stopped -> reaped
        self._add_container("c_old_compose", "exited", old, "/cds-objstore-proof-garage-1",
                            '{"com.docker.compose.project":"cds-objstore-proof","com.docker.compose.project.config_files":"/woodpecker/src/codeberg.org/x/docker-compose.objstore-proof.yml"}')
        # manually started stack on the agent host -> never touched
        self._add_container("c_manual", "exited", old, "/mvp-postgres-1",
                            '{"com.docker.compose.project":"mvp","com.docker.compose.project.config_files":"/home/ronalddev/cds-mvp/docker-compose.yml"}')
        # exited compose container of a project with a running member -> kept
        self._add_container("c_old_compose2", "exited", old, "/active-proj-x-1",
                            '{"com.docker.compose.project":"active-proj"}')
        self._add_container("c_running_compose2", "running", old, "/active-proj-y-1",
                            '{"com.docker.compose.project":"active-proj"}', volumes="active-proj_data")
        # volumes
        self._add_volume("wp_old_default", old, "map[]")
        self._add_volume("wp_busy_default", old, "map[]")
        self._add_volume("wp_young_default", young, "map[]")
        self._add_volume("woodpecker-agent-config", old, "map[]")
        self._add_volume("active-proj_data", old,
                         '{"com.docker.compose.project":"active-proj","com.docker.compose.volume":"data"}')
        self._add_volume("cds-objstore-proof_garage-data", old,
                         '{"com.docker.compose.project":"cds-objstore-proof","com.docker.compose.volume":"garage-data"}')
        # legacy manual-stack volume (containers long gone): kept by default,
        # reaped only with --include-all-compose
        self._add_volume("mvp_data", old,
                         '{"com.docker.compose.project":"mvp","com.docker.compose.volume":"data"}')
        # dangling images
        (self.state / "images.dangling").write_text("sha256:aaa\nsha256:bbb\n")
        # workspace links: one stale (volume gone, old), one fresh, one live
        (self.link_dir / "wp_gone_default").symlink_to("/nonexistent/wp_gone_default")
        os.utime(self.link_dir / "wp_gone_default", (ts_epoch(120), ts_epoch(120)), follow_symlinks=False)
        (self.link_dir / "wp_fresh_default").symlink_to("/nonexistent/wp_fresh_default")
        os.utime(self.link_dir / "wp_fresh_default", follow_symlinks=False)  # now
        (self.link_dir / "wp_old_default").symlink_to("/nonexistent/wp_old_default")
        os.utime(self.link_dir / "wp_old_default", follow_symlinks=False)  # fresh link to removed volume
        # stale link *directory* (seen on rootless hosts): volume gone, old
        (self.link_dir / "wp_localtest_default").mkdir()
        os.utime(self.link_dir / "wp_localtest_default", (ts_epoch(120), ts_epoch(120)))

    def _run(self, *args, docker=None, link_dir=None):
        env = dict(os.environ)
        env["STUB_STATE"] = str(self.state)
        cmd = ["sh", str(JANITOR), "--docker", str(docker or (self.bin / "docker")),
               "--link-dir", str(link_dir or self.link_dir), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)

    def test_usage_error_exit_2(self):
        r = self._run("--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown argument", r.stderr)

    def test_docker_missing_is_fail_soft(self):
        r = self._run("--apply", docker="/nonexistent/docker")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not usable", r.stdout)

    def test_dry_run_default_removes_nothing(self):
        r = self._run("--grace", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("[dry-run] would rm c_old_wp", out)
        self.assertIn("[dry-run] would rm c_old_compose", out)
        self.assertIn("[dry-run] would volume rm wp_old_default", out)
        self.assertIn("[dry-run] would prune 2 dangling image(s)", out)
        self.assertIn("[dry-run] would rm -rf link", out)
        # nothing young/running/agent-related
        for kept in ("c_young_wp", "c_running_wp", "wp-agent", "c_old_compose2",
                     "c_manual", "mvp_data",
                     "wp_busy_default", "wp_young_default", "woodpecker-agent-config",
                     "active-proj_data"):
            self.assertNotIn(f"would rm {kept}", out)
            self.assertNotIn(f"would volume rm {kept}", out)
        # no destructive docker calls in dry-run
        calls = self.state / "calls.log"
        self.assertFalse(calls.exists() and calls.read_text().strip())
        # links untouched
        self.assertTrue(os.path.lexists(self.link_dir / "wp_gone_default"))

    def test_apply_reaps_only_stale_leftovers(self):
        r = self._run("--apply", "--grace", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (self.state / "calls.log").read_text()
        # reaped: old exited wp container, old exited compose container (project stopped)
        self.assertIn("rm c_old_wp", calls)
        self.assertIn("rm c_old_compose", calls)
        # kept: young wp, running wp, agent, compose of active project, manual stack
        for kept in ("c_young_wp", "c_running_wp", "wp-agent", "c_old_compose2", "c_running_compose2", "c_manual"):
            self.assertNotIn(f"rm {kept}", calls)
        # volumes: unreferenced+old wp volume reaped; referenced/young/agent-config kept
        self.assertIn("volume rm wp_old_default", calls)
        # compose volume of the stopped project is unreferenced after rm -> reaped
        self.assertIn("volume rm cds-objstore-proof_garage-data", calls)
        for kept in ("wp_busy_default", "wp_young_default", "woodpecker-agent-config", "active-proj_data", "mvp_data"):
            self.assertNotIn(f"volume rm {kept}", calls)
        # images + build cache
        self.assertIn("image prune -f", calls)
        self.assertIn("builder prune --filter until=60m", calls)
        # stale link reaped, fresh link kept
        self.assertFalse(os.path.lexists(self.link_dir / "wp_gone_default"))
        self.assertTrue(os.path.lexists(self.link_dir / "wp_fresh_default"))
        # state actually gone
        self.assertFalse((self.state / "containers" / "c_old_wp.status").exists())
        self.assertFalse((self.state / "volumes" / "wp_old_default.labels").exists())

    def test_include_all_compose_reaps_legacy_manual_volumes(self):
        r = self._run("--apply", "--grace", "60", "--include-all-compose")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (self.state / "calls.log").read_text()
        # legacy unreferenced manual-project volume reaped with the flag,
        # but the manual container itself is still never removed
        self.assertIn("volume rm mvp_data", calls)
        self.assertNotIn("rm c_manual", calls)

    def test_grace_period_protects_recent_leftovers(self):
        # with a huge grace period nothing is old enough
        r = self._run("--apply", "--grace", "100000")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.state / "calls.log"
        if calls.exists():
            content = calls.read_text()
            self.assertNotIn("rm c_old_wp", content)
            self.assertNotIn("volume rm wp_old_default", content)
        self.assertTrue((self.state / "containers" / "c_old_wp.status").exists())

    def test_grace_accepts_trailing_m(self):
        # the docs/CHANGELOG cron example passes "--grace 60m"; must behave
        # exactly like the bare-number form (issue #1365)
        r = self._run("--apply", "--grace", "60m")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (self.state / "calls.log").read_text()
        self.assertIn("rm c_old_wp", calls)
        self.assertIn("volume rm wp_old_default", calls)
        self.assertIn("builder prune --filter until=60m", calls)
        self.assertFalse(os.path.lexists(self.link_dir / "wp_gone_default"))

    def test_grace_rejects_non_numeric(self):
        for bad in ("abc", "60x", "m"):
            r = self._run("--grace", bad)
            self.assertEqual(r.returncode, 2, f"--grace {bad!r} should be a usage error")
            self.assertIn("--grace must be a number of minutes", r.stderr)

    def test_stale_link_directory_is_reaped(self):
        # dry-run announces but does not remove the stale link directory
        r = self._run("--grace", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[dry-run] would rm -rf link", r.stdout)
        self.assertIn("wp_localtest_default", r.stdout)
        self.assertTrue((self.link_dir / "wp_localtest_default").is_dir())
        # apply removes both the stale symlink and the stale directory
        r = self._run("--apply", "--grace", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.lexists(self.link_dir / "wp_gone_default"))
        self.assertFalse(os.path.lexists(self.link_dir / "wp_localtest_default"))
        # fresh link (young) is kept
        self.assertTrue(os.path.lexists(self.link_dir / "wp_fresh_default"))

    def test_grace_strips_leading_zeros(self):
        # dash arithmetic treats leading zeros as octal: "08" would abort and
        # "010" would silently mean 8 minutes — both must work as decimal
        for grace in ("08", "010", "060m"):
            r = self._run("--apply", "--grace", grace)
            self.assertEqual(r.returncode, 0, f"--grace {grace}: {r.stderr}")
            calls = (self.state / "calls.log").read_text()
            self.assertIn("rm c_old_wp", calls, f"--grace {grace}")
            self.assertIn("builder prune --filter until=", calls)

    def test_link_dir_root_refused(self):
        r = self._run("--link-dir", "/", docker="/nonexistent/docker")
        # docker check happens after arg validation, so a usage error wins
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing unsafe --link-dir", r.stderr)

    def test_log_dir_archives_logs_before_removing_container(self):
        log_dir = Path(self.tmp.name) / "janitor-logs"
        r = self._run("--apply", "--grace", "60", "--log-dir", str(log_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (self.state / "calls.log").read_text().splitlines()
        # logs are archived before the container is removed
        self.assertLess(calls.index("logs c_old_wp"), calls.index("rm c_old_wp"))
        self.assertLess(calls.index("logs c_old_compose"), calls.index("rm c_old_compose"))
        archived = sorted(p.name for p in log_dir.glob("*.log"))
        # exactly the two reaped containers are archived, named <name>-<created>.log
        self.assertEqual(len(archived), 2)
        self.assertTrue(any(n.startswith("wp_old-") for n in archived))
        self.assertTrue(any(n.startswith("cds-objstore-proof-garage-1-") for n in archived))
        for n in archived:
            self.assertIn("stub log line", (log_dir / n).read_text())
        # kept containers are not archived
        self.assertFalse(list(log_dir.glob("*young*")))
        self.assertFalse(list(log_dir.glob("*manual*")))

    def test_log_dir_dry_run_archives_nothing(self):
        log_dir = Path(self.tmp.name) / "janitor-logs"
        r = self._run("--grace", "60", "--log-dir", str(log_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[dry-run] would archive logs of /wp_old", r.stdout)
        self.assertIn("[dry-run] would archive logs of /cds-objstore-proof-garage-1", r.stdout)
        # dry-run is side-effect free: no log dir created, no docker logs call
        self.assertFalse(log_dir.exists())
        calls = self.state / "calls.log"
        self.assertFalse(calls.exists() and "logs" in calls.read_text())

    def test_no_log_dir_means_no_archiving(self):
        r = self._run("--apply", "--grace", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (self.state / "calls.log").read_text()
        self.assertNotIn("logs", calls)

    def test_log_grace_prunes_old_archives_default_7d(self):
        log_dir = Path(self.tmp.name) / "janitor-logs"
        log_dir.mkdir()
        old_log = log_dir / "wp_ancient-100.log"
        old_log.write_text("old")
        fresh_log = log_dir / "wp_recent-200.log"
        fresh_log.write_text("fresh")
        other = log_dir / "not-a-log.txt"
        other.write_text("keep me")
        old_ep = int((datetime.now(UTC) - timedelta(days=8)).timestamp())
        fresh_ep = int((datetime.now(UTC) - timedelta(days=1)).timestamp())
        os.utime(old_log, (old_ep, old_ep))
        os.utime(fresh_log, (fresh_ep, fresh_ep))
        r = self._run("--apply", "--grace", "60", "--log-dir", str(log_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(old_log.exists())       # 8d old > default 7d retention
        self.assertTrue(fresh_log.exists())      # 1d old < 7d
        self.assertTrue(other.exists())          # only *.log children are managed
        self.assertIn("older than 7d", r.stdout)

    def test_log_grace_custom_with_trailing_d(self):
        log_dir = Path(self.tmp.name) / "janitor-logs"
        log_dir.mkdir()
        eight_days = log_dir / "wp_8d-100.log"
        eight_days.write_text("x")
        forty_days = log_dir / "wp_40d-100.log"
        forty_days.write_text("x")
        for name, days in ((eight_days, 8), (forty_days, 40)):
            ep = int((datetime.now(UTC) - timedelta(days=days)).timestamp())
            os.utime(name, (ep, ep))
        r = self._run("--apply", "--grace", "60", "--log-dir", str(log_dir),
                      "--log-grace", "30d")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(eight_days.exists())     # 8d < 30d retention
        self.assertFalse(forty_days.exists())    # 40d > 30d
        self.assertIn("older than 30d", r.stdout)

    def test_log_grace_rejects_non_numeric(self):
        for bad in ("abc", "7x", "d"):
            r = self._run("--log-dir", str(Path(self.tmp.name) / "x"), "--log-grace", bad)
            self.assertEqual(r.returncode, 2, f"--log-grace {bad!r} should be a usage error")
            self.assertIn("--log-grace must be a number of days", r.stderr)

    def test_log_dir_root_refused(self):
        r = self._run("--log-dir", "/", docker="/nonexistent/docker")
        # arg validation happens before the docker check, so usage error wins
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing unsafe --log-dir", r.stderr)

    def test_link_dir_symlink_is_resolved(self):
        # a symlinked --link-dir must be resolved before reaping, so rm -rf
        # can never escape through it
        link_alias = Path(self.tmp.name) / "w-alias"
        link_alias.symlink_to(self.link_dir)
        r = self._run("--apply", "--grace", "60", link_dir=link_alias)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.lexists(self.link_dir / "wp_gone_default"))
        self.assertFalse(os.path.lexists(self.link_dir / "wp_localtest_default"))


def ts_epoch(minutes_ago: float) -> int:
    return int((datetime.now(UTC) - timedelta(minutes=minutes_ago)).timestamp())


if __name__ == "__main__":
    unittest.main()
