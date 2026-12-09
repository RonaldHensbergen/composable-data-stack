# CI on Codeberg (migration from GitHub Actions)

The repository migrated from GitHub to Codeberg
(<https://codeberg.org/composable-data-stack/composable-data-stack>). The
GitHub Actions under `.github/workflows/` were migrated to the two CI systems
Codeberg offers:

| GitHub workflow | New location | System | Why |
| --- | --- | --- | --- |
| `ci.yml` | `.woodpecker/ci.yml` (+ `ci-runtime.yml`) | Woodpecker | needs service containers (postgres/mysql, started with CI-sized memory profiles so the shared agent's OOM killer does not reap them — issue #1373) and >10 min; linux/amd64 only, so the macos/windows test legs were dropped |
| `docker-smoke-test.yml` | `.woodpecker/docker-smoke-test.yml` | Woodpecker (shared agents) | daemonless kaniko build smoke since #1379; runtime compose smoke moved to `k8s-e2e-vm.yml` |
| `k8s-e2e.yml` | folded into `.woodpecker/k8s-e2e-vm.yml` | Woodpecker, `docker=true` agent (resources only) | since #1379 the e2e runs against k3s inside qemu VMs started directly in the step container (no docker socket) |
| `mvp-proof.yml` | `.woodpecker/mvp-proof.yml` (runtime half folded into `k8s-e2e-vm.yml`) | Woodpecker | runtime proof runs in the nested VM since #1379 |
| `build-python-package.yml` | inlined into `.woodpecker/release.yml`, `pypi.yml`, `testpypi.yml`; wheel smoke → `.woodpecker/package-smoke.yml` | Woodpecker | Woodpecker has no reusable workflows / cross-pipeline artifacts |
| `publish-images.yml` | `.woodpecker/publish-images.yml` + `publish-images-update-fixture.yml` | Woodpecker (shared agents) | daemonless kaniko build + tar + trivy gate + skopeo copy + cosign since #1379 |
| `image-security-scan.yml` | `.woodpecker/image-security-scan.yml` | Woodpecker (shared agents) | trivy; push legs kaniko build + `--input` archive, cron scans published digests daemonless |
| `trivyignore-audit.yml` | `.woodpecker/trivyignore-audit.yml` | Woodpecker | trivy remote scans of 14 fixture images |
| `mutation-tests.yml` | `.woodpecker/mutation-tests.yml` | Woodpecker | weekly full matrix exceeds hosted Forgejo runner caps; cron/manual runs are sharded into sequential `mutmut run` chunks with `--max-children 2` so the shared agent's OOM killer does not reap the step (issue #1385) |
| `release.yml` / `pypi.yml` / `testpypi.yml` | `.woodpecker/release.yml` / `pypi.yml` / `testpypi.yml` | Woodpecker | tag-triggered; Forgejo release via REST, PyPI via token |
| `auto-merge.yml` | `.woodpecker/auto-merge.yml` | Woodpecker cron `auto-merge-sweep` + manual | `workflow_run` unsupported → 15-min cron sweep; merge only when head status is green |
| `new-contributor-check.yml` | `.woodpecker/new-contributor-check.yml` | Woodpecker cron `new-contributor-check-sweep` + manual | `author_association` derived via API |
| `branch-hygiene.yml` | `.woodpecker/branch-hygiene.yml` | Woodpecker cron `branch-hygiene-daily` + manual | fj/REST helpers |
| `contract-coverage.yml` | `.woodpecker/contract-coverage.yml` | Woodpecker (push/PR check + cron `contract-coverage-weekly` for drift issues) | pure python + fj/REST helpers |
| `roadmap-freshness.yml` | `.woodpecker/roadmap-freshness.yml` | Woodpecker cron `roadmap-freshness-biweekly` + manual | script reads the Forgejo REST API when `FORGEJO_API_URL` is set |
| `issue-project-order.yml` | `.woodpecker/issue-project-order.yml` | Woodpecker cron `issue-project-order-sweep` + manual | Projects v2 → label-backed (see below) |
| `release-tag-reminder.yml` | `.woodpecker/release-tag-reminder.yml` | Woodpecker (push to main, `v*` tags, cron `release-tag-reminder-daily`, manual) | release-event poll only on tag events |
| `version-bump.yml` | `.woodpecker/version-bump.yml` | Woodpecker cron `version-bump-weekly` + manual | git-auto-semver → inline semver calc; create-pull-request → git push + `fj_post` REST call (not the fj binary — it needs libssl.so.3, issue #1442) |
| `biweekly-issue-audit.yml` | `.forgejo/paused-workflows/` | **paused** | uses `actions/ai-inference` (GitHub Models) — no Codeberg equivalent yet |
| `practices-audit.yml` | `.forgejo/paused-workflows/` | **paused** | same reason |

The eight light automations were first ported to `.forgejo/workflows/` for
hosted Forgejo Actions, but Codeberg disabled hosted Actions for this repo
(pipeline volume / ToS, issue #1357), so they now run as **Woodpecker cron
pipelines** under `.woodpecker/` (decision "option D" in #1357).
`.forgejo/workflows/` stays in the repo dormant: Forgejo only reads it when
the repo's Actions unit is enabled, and it documents the original GitHub
semantics the ports preserve.

`.github/workflows/` is **kept for now**: Forgejo only reads
`.forgejo/workflows/` and Woodpecker only reads `.woodpecker/*.yml`, so the
old GitHub files are inert on Codeberg, but several tests and scripts still
reference them (follow-up item 7 below). Remove `.github/workflows/` once those
are ported.

## CLI access: `fj` (forgejo-cli) + REST helpers

Forgejo has no `gh` CLI and no GraphQL API, so CI uses the native
[**fj**](https://codeberg.org/forgejo-contrib/forgejo-cli) CLI
(`forgejo-cli` releases, pinned `v0.7.0`, tarball SHA-256 verified against a
per-version pin before install) plus a small REST helper library:

- **Forgejo Actions**: the composite action `.forgejo/actions/setup-fj`
  installs the pinned fj binary, writes its `keys.json` into the workspace
  (`.ci-fj/`, gitignored; picked up via `XDG_DATA_HOME`) with the automatic
  `${{ github.token }}`, and exports `FORGEJO_API_URL` / `FORGEJO_REPOSITORY` /
  `FORGEJO_TOKEN` / `FJ_FALLBACK_HOST` for later steps.
- **Woodpecker**: one `setup-fj` step per pipeline runs
  `bash .forgejo/lib/setup-fj.sh`, which does the same with the
  `codeberg_token` secret. Woodpecker runs every step in a fresh container
  and only the workspace is shared, so the script also installs fj and a
  static jq into `.ci-fj/bin/` in the workspace; `.forgejo/lib/api.sh`
  prepends that directory to `PATH` in every later step that sources it.
- **REST helpers**: `.forgejo/lib/api.sh` (source it in a step) provides
  `fj_get/fj_post/fj_patch`, `ensure_label`, `find_open_issue`,
  `search_open_issues`, `create_issue`, `head_status`, `open_labeled_prs`,
  `merge_pr_if_green`, `release_is_draft`, and the label-backed project
  helpers below.

Division of labor: `fj` covers the human-shaped commands —
`fj issue create|edit|comment|close|search|view`,
`fj pr create|edit|comment|merge|search|view`,
`fj release create|edit|view|asset create` — invoked with `-R origin`
(issue/pr) or `-r "$FORGEJO_REPOSITORY"` (release). Everything `fj` cannot
do — JSON queries, label management, commit-status checks, the label-backed
project — goes through the Forgejo REST API (`$FORGEJO_API_URL`) via the
helpers in `.forgejo/lib/api.sh`, since fj has no `--json` output mode.

Python scripts (`scripts/check_agent_policy.py`,
`scripts/check_branch_hygiene.py`, `scripts/check_roadmap_freshness.py`)
shell out to `gh` on GitHub; on Codeberg they read the Forgejo REST API via
`scripts/forgejo_rest.py` when `FORGEJO_API_URL` is set (the repo is public,
so the read-only checks work anonymously without a token).

### Roadmap "project" on Codeberg

GitHub Projects v2 does not exist on Forgejo and fj has no `project`
commands. The roadmap project is backed by repository labels —
`roadmap-project` (membership), `order:<n>` (Order field), `status:<value>`
(Status field) — manipulated by the `project_items_json` / `project_add` /
`project_set_field` helpers in `.forgejo/lib/api.sh`.
`scripts/assign_project_order.py` works unmodified against the synthesized
`items.json`. `tools/next_issue.py` is dual-backend: with `FORGEJO_API_URL`
set it reads the label-backed project over the Forgejo REST API (same skip
rules as the GitHub path); without it, it uses `gh` + GitHub Projects as
before. **Follow-up:** `tools/issue_context.py` still reads the GitHub
project via `gh` — port it to the labels in a follow-up.

## Runners

- **Forgejo Actions** (hosted, open alpha): labels `codeberg-tiny` (1 CPU/2 GB/2 min),
  `codeberg-small` (2/4/5 min), `codeberg-medium` (4/8/10 min), plus `-lazy`
  variants. No Docker daemon. **Disabled for this repo** (pipeline volume /
  ToS, issue #1357) — `.forgejo/workflows/` is dormant and the light
  automations run as Woodpecker crons instead.
- **Woodpecker CI** at <https://ci.codeberg.org>: request access via the
  Codeberg-e.V. requests form, then enable the repo at
  <https://ci.codeberg.org/repos/add>. Since #1379 **no pipeline mounts the
  host docker socket** (`volumes:` needs the repo's Trusted → Volumes
  setting, which even a repo admin cannot set on ci.codeberg.org — the API
  PATCH returns 403): builds are daemonless kaniko, and the only pipeline
  still routed to a self-hosted agent (`k8s-e2e-vm.yml`,
  `labels: {docker: "true"}`, purely for CPU/RAM) runs qemu directly in the
  step container with a TCG fallback when `/dev/kvm` is unavailable.

### Host janitor (leftover cleanup on `docker=true` agent hosts)

Killed or cancelled pipelines skip their in-pipeline cleanup steps, so on a
self-hosted agent host stopped Woodpecker step containers (label `wp_uuid`),
stopped compose proof stacks (label `com.docker.compose.project`), their
`wp_*_default` workspace volumes, stale `/woodpecker/w/<volume>` symlinks,
dangling images and old build cache accumulate after jobs finish.
`scripts/ci/wp-janitor.sh` reaps them. It is **dry-run by default** (`--apply`
executes) and never touches running containers, the `wp-agent` container,
volumes referenced by any container, or anything younger than `--grace`
(default 60 minutes). Compose stacks are only reaped when they are provably
CI-owned — the container label `com.docker.compose.project.config_files` must
point into the Woodpecker workspace (`/woodpecker/...`) — so stacks you start
manually on the agent host are never touched; `--include-all-compose` reaps
legacy unreferenced compose volumes of unknown origin (one-time cleanup).
Install it on every `docker=true` agent host, e.g.:

```cron
17 * * * * root /usr/local/sbin/wp-janitor.sh --apply --grace 60m --link-dir /woodpecker/w --log-dir /var/log/wp-janitor/containers >> /var/log/wp-janitor.log 2>&1
```

(copy the script from a repo checkout to `/usr/local/sbin/` first; `--grace`
takes bare minutes or with a trailing `m` — `60` and `60m` are equivalent —
and `--link-dir` coordinates with the per-workflow workspace-link watcher of
issue #1362 and reaps entries whose volume is already gone, whether they are
stale symlinks or leftover directories). With `--log-dir`, the janitor first
archives the logs of every container it reaps (`docker logs --timestamps`
into `<log-dir>/<container-name>-<created>.log`, so the logs outlive the
container — useful for killed pipelines whose server-side log capture is
incomplete) and prunes archived `*.log` files older than `--log-grace` days
(default `7`, accepts a trailing `d`); point `--log-dir` at a dedicated
directory, only its direct `*.log` children are managed, and it is resolved
through `readlink -f` and refused when it is `/`. Covered by
`tests/test_wp_janitor.py` against a stubbed docker CLI.

## Secrets / variables to configure

Forgejo repo secrets (Settings → Actions → Secrets) — actually **none** needed:
the light workflows use the automatic `${{ github.token }}`.

Woodpecker repo secrets (ci.codeberg.org → repo → Settings → Secrets):

| Secret | Used by | Notes |
| --- | --- | --- |
| `codeberg_token` | `fj` login + REST helpers in Woodpecker pipelines (issue filing, releases, PRs) + registry login for `codeberg.org` + `RENOVATE_TOKEN` in `renovate.yml` | Codeberg access token with `read:user`, `read:organization`, `read:issue,write:issue`, `read:repository,write:repository` **plus `read:package,write:package`** (needed to push images to the Codeberg package registry). `read:user` is required by Renovate's init call to `GET /api/v1/user`; `read:organization` is required because the Forgejo platform looks up `GET /api/v1/orgs/<org>` when the repo lives in an org (403 aborts the repo run) |
| ~~`sonar_token`~~ | — | intentionally **not** set: the sonarcloud step was removed from `ci.yml` (SonarCloud binds GitHub/GitLab ALMs only, and a missing secret would fail every push pipeline). Replaced by the OSS code-analysis stack in #1362 |
| `dockerhub_username` / `dockerhub_token` | `publish-images.yml` | Docker Hub **access token** (Account Settings → Security), not the account password; replaces `RONALDSOEVEREIN_LOGIN` |
| `cosign_private_key` / `cosign_password` / `cosign_public_key` | `publish-images.yml` | `cosign generate-key-pair`; replaces keyless OIDC signing |
| `pypi_api_token` / `testpypi_api_token` | `pypi.yml` / `testpypi.yml` | replaces OIDC trusted publishing |

Woodpecker cron jobs to create in repo settings (each maps to a
`when: {event: cron, cron: <name>}`):

| Cron name | Schedule (UTC) | Pipeline |
| --- | --- | --- |
| `publish-images-weekly` | `17 4 * * 1` | publish-images(+update-fixture) |
| `image-security-scan-daily` | `23 3 * * *` | image-security-scan |
| `trivyignore-audit-daily` | `47 3 * * *` | trivyignore-audit |
| `mutation-tests-weekly` | `5 6 * * 4` | mutation-tests |
| `mvp-proof-weekly` | `17 3 * * 1` | mvp-proof (runtime proof runs in k8s-e2e-vm) |
| `k8s-e2e-vm-weekly` | `43 3 * * 1` | k8s-e2e-vm (nested-VM k8s e2e + compose runtime smoke; folded the old `k8s-e2e-weekly`) |
| `auto-merge-sweep` | `*/15 * * * *` | auto-merge |
| `new-contributor-check-sweep` | `*/30 * * * *` | new-contributor-check |
| `branch-hygiene-daily` | `0 8 * * *` | branch-hygiene |
| `contract-coverage-weekly` | `41 6 * * 3` | contract-coverage (drift issue) |
| `roadmap-freshness-biweekly` | `23 7 * * 2` | roadmap-freshness |
| `issue-project-order-sweep` | `*/20 * * * *` | issue-project-order |
| `release-tag-reminder-daily` | `43 8 * * *` | release-tag-reminder |
| `version-bump-weekly` | `0 9 * * 1` | version-bump |
| `renovate-weekly` | `27 5 * * 1` | renovate |

Schedules match the original GitHub/Forgejo cron times. The automation
pipelines also accept `manual` events, so they can be triggered from the
Woodpecker UI without waiting for the cron.

### Optional nested VMs (qemu) in the `docker=true` agent

`.woodpecker/k8s-e2e-vm.yml` runs real VMs *inside* the agent without any
host docker socket or volumes trust (#1379): the step container installs
`qemu-system-x86` via apt and `scripts/ci/nested-vm.sh` boots the VMs
directly. KVM (`/dev/kvm`) is used when present; otherwise qemu falls back
to TCG software emulation (`nested-vm.sh accel` prints the selected mode),
so the pipeline works on any agent. This is strictly opt-in:

- **Opt-in pipeline:** `.woodpecker/k8s-e2e-vm.yml` triggers only on `manual`
  and the `k8s-e2e-vm-weekly` cron — never on `push`/`pull_request`, so PR
  gating and default CI are unaffected.
- **Cluster lifecycle:** `scripts/ci/nested-vm.sh up|down|check|status|accel|node-ssh`
  boots N qemu VMs (default 3 x 2 vCPU / 8 GB) running a pinned k3s, with all
  state under `.ci-tmp/vm-state` in the workflow's own workspace
  (parallel-safe; reaped by the step's EXIT trap). Inter-VM traffic uses a
  shared qemu mcast socket network; the step container reaches node0's
  ssh/6443 via user-net `hostfwd` ports derived from a hash of the state dir,
  so concurrent workflows never collide on ports either. `up --docker`
  additionally installs dockerd + the compose plugin in the guests (the VM
  is the isolation boundary).
- **What runs there:** the k8s e2e (formerly `k8s-e2e.yml`; `make k3d-e2e`
  with `CDS_VM_CLUSTER=1`, images built daemonless by kaniko in
  `scripts/k8s/build-images.sh` and imported into node0 via
  `k3s ctr images import` over ssh) and the compose runtime smoke (formerly
  `docker-smoke-test` / `mvp-proof-runtime`, via `scripts/ci/vm-compose-smoke.sh`
  against the in-VM dockerd).
- **Host setup (optional):** `scripts/ci/nested-vm-host.sh setup` loads the
  KVM module on the agent host so the VMs can use KVM instead of TCG;
  `scripts/ci/nested-vm-host.sh check` reports availability (exit 0 usable /
  3 unavailable). Without it the pipeline simply uses TCG.

## Deliberate behavior changes / follow-ups

1. **Keyless cosign → key-based.** GitHub OIDC (`token.actions.githubusercontent.com`)
   does not exist on Codeberg. `tests/fixtures/signed-images.json` `trustRoot`
   (oidcIssuer/certificateIdentityRegexp, `keyless: true`) and the tests that
   assert it (`tests/test_validate_cli_sbom.py`, `tests/test_publish_images_workflow.py`)
   must be updated to the key-based trust root.
2. **PyPI attestations dropped** (they required OIDC); uploads use API tokens.
3. **auto-merge**: Forgejo has no auto-merge queue and no `workflow_run` event;
   the workflow now merges directly when the labeled non-fork PR's head commit
   status is `success` (checked via the commit-status API), on PR events and a
   15-minute cron sweep.
4. **new-contributor-check**: `author_association` is not in Forgejo webhook
   payloads; first-time = not a collaborator and no previously merged PR.
5. **macos/windows CI legs dropped** (Codeberg Woodpecker is linux/amd64 only).
6. **Artifacts**: Forgejo Actions keeps `actions/upload-artifact`; Woodpecker
   has none — reports/SBOMs stay in the workspace and are echoed to logs.
7. **Scripts and tests still referencing GitHub** (out of scope for the
   workflow migration, and the reason `.github/workflows/` is kept): the tests
   `tests/test_publish_images_workflow.py`, `tests/test_profile_matrix.py`,
   `tests/test_mutation_tests_workflow.py`, `tests/test_cds_workflow.py` and
   `tests/test_agent_policy.py` parse the old workflow files;
   `scripts/check_prompts.py` and `scripts/check_agent_policy.py`
   scan/protect `.github/workflows/` — repoint to `.forgejo/workflows/` and
   `.woodpecker/`; `scripts/check_agent_policy.py` reads PR labels via
   `scripts/forgejo_rest.py` when `FORGEJO_API_URL` is set (wired in
   `.woodpecker/ci.yml`); `tools/*.py|sh`
   (`issue_context.py`, `start_pr.sh`, …) still use `gh` +
   GitHub Projects (`next_issue.py` is dual-backend since the port);
   `scripts/build_cra_release_evidence_manifest.py` and
   `scripts/render_support_notice.py` hardcode github.com URLs;
   `docs/*.md` reference workflow paths.
8. **Dependabot** (`.github/dependabot.yml`) does not run on Codeberg; the repo
   already has `renovate.json` — Renovate now runs on Codeberg as the Woodpecker
   cron pipeline `.woodpecker/renovate.yml` (weekly `renovate-weekly` + manual,
   platform `forgejo` against `https://codeberg.org/api/v1`, authenticated with
   the existing `codeberg_token` secret, image pinned to the same renovate
   version as the `lint-node` self-pin) (issue #1380). Delete
   `.github/dependabot.yml` once Renovate has produced its first update PRs.
9. **Branch protection / required checks** are configured on Codeberg (rule
   `main` on branch `main`, set via the Forgejo REST API): direct pushes are
   disabled (PR-only), merges require the Woodpecker checks
   `ci/woodpecker/pr/ci` and `ci/woodpecker/pr/ci-runtime` (ci.codeberg.org
   reports commit statuses) plus one approving review, block on rejected
   reviews and on outdated branches, and dismiss stale approvals. Only the
   always-on PR pipelines are required contexts — path-filtered pipelines
   (e.g. `image-security-scan`) never report a status on PRs that do not
   touch their paths, so requiring them would block unrelated PRs. Admins
   keep the merge override for the maintainer's own PRs (see
   `docs/maintainer-merge-policy.md`); the `auto-merge-sweep` cron therefore
   leaves PRs without an approving review open for the normal path.
10. The two AI-audit workflows are paused (see `.forgejo/paused-workflows/`).
11. Woodpecker 3 runs step commands with the image's `/bin/sh` (dash on the
    Debian-based images), not bash: step scripts are POSIX-sh only (no `<<<`
    herestrings, arrays, `${!var}` indirection, `/dev/tcp`, or `source`), and
    envsubst parses every string in the pipeline config, so shell
    metacharacters must not appear literally in comments. `ci.yml` also sets a
    full clone (`clone.git.settings.depth: 0`, `partial: false`) because
    Woodpecker's default depth-1 partial clone breaks
    `check_agent_policy.py`'s `git log origin/main..HEAD`. Variable
    visibility (verified with a probe pipeline on ci.codeberg.org): only
    `CI_*` built-ins and `matrix:` axes are substituted by envsubst in
    single-`$` form (`${VAR}`); user-defined variables — root `variables:`
    entries and step `environment:` entries — are **not** envsubst-visible
    (single-`$` refs are silently emptied) and are only injected into the
    step's runtime env, so they must be referenced as `$$VAR`. Root
    `variables:` is the anchor-definition area (consumed via
    `environment: *anchor`, see `ci.yml`); plain root entries are not
    injected anywhere at runtime.
12. Since #1379 no Woodpecker pipeline mounts the host docker socket
    (`volumes:` at pipeline root is a schema warning that is silently
    stripped, and step-level `volumes:` needs the server-granted Volumes
    trust, which repo admins cannot set on ci.codeberg.org). All builds are
    daemonless kaniko (`ghcr.io/osscontainertools/kaniko` debug image pinned by
    digest — `v1.24.0-5-debug` = `sha256:b76b846e...`, since the mutable tag let
    shared agents run a mismatched executor whose libs leaked into the
    unpacked base image, #1425 — plus `scripts/ci/kaniko-build.sh`;
    buildah/rootless podman need
    `unshare(CLONE_NEWUSER)`, which the unprivileged step containers don't
    have — pipeline 221). `publish-images`/`image-security-scan` build with
    `kaniko --no-push --tar-path`, gate/scan the docker-archive tar with
    trivy `--input`, and publish via `skopeo copy` (`docker-archive:` /
    `docker://` — no daemon), so they run on the shared agents; every build
    is wrapped in `timeout 1800s` so a hung build fails cleanly instead of
    being killed by the agent (#1376). Before pushing, `gate-publish-codeberg`
    prunes old `sha-*` tags (`skopeo list-tags` + `skopeo delete`, keeping the
    newest 1 per family plus the tag about to be pushed, never `*-latest`) so
    the org's finite package quota on codeberg.org does not fill up — pushes
    otherwise fail with `413 enforcePackagesQuota` (pipelines 399/412/414/417/420, issue #1414). Because the org quota stays exhausted even after pruning, the codeberg.org publish is disabled by default (`PUBLISH_CODEBERG: "false"` in `gate-publish-codeberg`); `publish-dockerhub` pushes the gated tar straight to Docker Hub, the registry of record, and `tests/fixtures/signed-images.json` tracks the Docker Hub entries only.
    The runtime proofs that genuinely
    need a daemon (compose smoke, k8s e2e) run inside qemu VMs started
    directly in the `k8s-e2e-vm.yml` step container (TCG fallback when no
    KVM) — see "Optional nested VMs" above. The `mutation-tests` weekly
    cron stays capped at `timeout 3600` (PR runs at 180s).
13. **GitHub is bot-only; Codeberg is canonical for humans.** Human issues and
    PRs are handled on Codeberg. On GitHub, agents only handle issues/PRs not
    authored by `RonaldHensbergen` (bot-created: the agent itself,
    Renovate/Dependabot); anything under his name is cross-linked to Codeberg
    instead of being discussed there. Applies to newly created items —
    existing GitHub issues/PRs predate the convention and stay put.

## Self-hosted `docker=true` agents

Since #1379 only `.woodpecker/k8s-e2e-vm.yml` still carries
`labels: {docker: "true"}` — purely for CPU/RAM (the nested VMs are
emulated with TCG when no KVM is present), not for a docker socket. No
pipeline mounts `/var/run/docker.sock` anymore, so the repo's Trusted →
Volumes setting is not needed. Current agents:

- `ronald-local-docker` — the laptop, rootless Docker. Rootless needs the
  `cpuset` cgroup delegated to the user slice
  (`/etc/systemd/system/user-1000.slice.d/10-delegate.conf` +
  `systemctl daemon-reload`, plus the runtime
  `echo +cpuset > .../cgroup.subtree_control` if the slice is already active),
  and the agent's healthcheck server disabled (`WOODPECKER_HEALTHCHECK=false`,
  container started with `--no-healthcheck`) so it doesn't occupy host port
  3000.
- `hetzner-dev` — a rootful-Docker VM (ssh host `hetzner-dev`), higher
  `WOODPECKER_MAX_WORKFLOWS`; it is exhausted first, the laptop is the
  fallback. Optionally run `sudo scripts/ci/nested-vm-host.sh setup` on it
  once to load the KVM module so the nested VMs use KVM instead of TCG.

Runtime proofs that need a daemon no longer use nested docker on the agent
host: the compose smoke runs inside a qemu VM's own dockerd
(`scripts/ci/vm-compose-smoke.sh`) and the k8s e2e runs against k3s in the
VMs (`CDS_VM_CLUSTER=1 make k3d-e2e`), both driven from the `k8s-e2e-vm.yml`
step that booted the VMs. `scripts/ci/compose-project-env.sh` still derives
the per-(pipeline, workflow) compose project name and `CDS_*_PORT` host-port
band from `CI_PIPELINE_NUMBER` + `CI_WORKFLOW_NAME` (the `ci` environment
overlay renders `127.0.0.1:${CDS_*_PORT}:...` placeholders, which compose
resolves from these), so concurrent stacks never fight over
5432/3000/6379/8088. The older socket-based helpers (`scripts/ci/nested-run.sh`,
`scripts/ci/nested-workspace-prefix.sh`) are kept for local debugging on a
host that does have a docker socket; no CI pipeline uses them anymore.
