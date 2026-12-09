import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from cli.planner import build_plan
from cli.renderer import render_compose

_OWNER = "ronaldhensbergen"
_ON_KEY = True
_STATIC_SECRET = re.compile(r"secrets\.(?!GITHUB_TOKEN)\w+")


class PublishImagesWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        workflow_path = repo_root / ".github" / "workflows" / "publish-images.yml"
        self.workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]
        self.publish_steps = self.jobs["publish"]["steps"]

    def test_does_not_trigger_on_pull_requests(self) -> None:
        triggers = self.workflow[_ON_KEY]
        self.assertNotIn("pull_request", triggers)
        self.assertIn("push", triggers)
        self.assertEqual(triggers["push"]["branches"], ["main"])

    def test_has_permissions_required_for_keyless_signing(self) -> None:
        perms = self.jobs["publish"]["permissions"]
        self.assertEqual(perms.get("id-token"), "write")
        self.assertEqual(perms.get("packages"), "write")

    def test_no_static_secrets_referenced(self) -> None:
        raw = yaml.dump(self.jobs["publish"])
        matches = _STATIC_SECRET.findall(raw)
        self.assertEqual(
            matches, [], f"found non-GITHUB_TOKEN secret references: {matches}"
        )

    def test_signing_and_attestation_use_the_digest_not_a_tag(self) -> None:
        for step_name in ("Sign image (keyless)", "Attest SBOM", "Attest provenance"):
            with self.subTest(step=step_name):
                step = next(s for s in self.publish_steps if s.get("name") == step_name)
                self.assertIn("steps.push.outputs.digest", step["run"])

    def test_push_build_and_gate_run_in_order_before_push(self) -> None:
        # The vulnerability gate must scan the locally built image before the
        # push step so a HIGH/CRITICAL finding blocks publication entirely.
        names = [s.get("name") for s in self.publish_steps]
        build_idx = names.index("Build image for publication")
        gate_idx = names.index("Gate on HIGH/CRITICAL vulnerabilities before push")
        push_idx = names.index("Push image")
        self.assertLess(build_idx, gate_idx)
        self.assertLess(gate_idx, push_idx)
        build_run = self.publish_steps[build_idx]["run"]
        self.assertNotIn("docker push", build_run, "build must not push")
        self.assertIn(
            ":scan", build_run, "build must tag a local :scan image for the gate"
        )
        push_run = self.publish_steps[push_idx]["run"]
        self.assertIn("docker push", push_run)
        digest_output = [s for s in self.publish_steps if s.get("id") == "push"]
        self.assertEqual(
            len(digest_output), 1, "digest must be produced by the push step"
        )
        self.assertIn("$(docker inspect", push_run)
        self.assertIn('echo "digest=$digest" >> "$GITHUB_OUTPUT"', push_run)

    def test_push_step_selects_the_published_repodigest_and_fails_closed(self) -> None:
        # Regression test for #1333/#1334: the built image carries several
        # tags (the published $ref plus the local-only cds/<name>:scan gate
        # tag) and current buildx records a RepoDigest for each of them, so
        # '{{index .RepoDigests 0}}' can resolve to the unpushed cds/<name>
        # entry; cosign then resolves that reference against docker.io and
        # the publish fails with UNAUTHORIZED (main runs 44620091483 and
        # 44722015312), which stalled republishing the Go 1.27.4 images and
        # left the daily scan re-flagging CVE-2026-97054. The push step must
        # select the RepoDigest entry belonging to $ref and fail closed when no
        # entry matches, in both the ghcr.io and the Docker Hub job. Docker Hub
        # stores RepoDigests with the registry prefix normalized away
        # (ronaldsoververeion/<name>@... instead of docker.io/...), so the match
        # must compare registry-normalized repository paths (#1340, main run
        # 44810946507) and then re-emit the full $ref@digest for cosign.
        for job_name in ("publish", "publish-dockerhub"):
            with self.subTest(job=job_name):
                push_step = next(
                    s
                    for s in self.jobs[job_name]["steps"]
                    if s.get("name") == "Push image"
                )
                run = push_step["run"]
                self.assertNotIn("--format='{{index .RepoDigests 0}}'", run)
                self.assertIn("--format='{{json .RepoDigests}}'", run)
                self.assertIn('--arg ref "$ref"', run)
                self.assertIn("def norm", run)
                self.assertIn("select(($p[0] | norm) == ($ref | norm))", run)
                self.assertIn('digest="$ref@$digest"', run)
                self.assertIn('if [ -z "$digest" ] || [ "$digest" = "null" ]', run)
                self.assertIn("exit 1", run)
                self.assertIn('echo "digest=$digest" >> "$GITHUB_OUTPUT"', run)

    def _find_vuln_gate(self, job: dict) -> dict:
        return next(
            s
            for s in job["steps"]
            if s.get("name") == "Gate on HIGH/CRITICAL vulnerabilities before push"
        )

    def test_vuln_gate_fails_publish_on_high_critical(self) -> None:
        gate = self._find_vuln_gate(self.jobs["publish"])
        with_ = gate["with"]
        self.assertEqual(with_.get("severity"), "HIGH,CRITICAL")
        self.assertEqual(with_.get("exit-code"), "1")
        self.assertEqual(with_.get("ignore-unfixed"), "true")
        self.assertEqual(with_.get("scanners"), "vuln")
        self.assertEqual(
            with_.get("image-ref"),
            "cds/${{ matrix.image.name }}${{ matrix.image.variant != '' && format('-{0}', matrix.image.variant) || '' }}:scan",
        )
        self.assertEqual(with_.get("trivyignores"), ".trivyignore")
        self.assertNotIn("output", with_, "gate must stream findings to the run log")
        # Trivy CLI must be pinned the same way as the SBOM step.
        self.assertRegex(str(with_.get("version")), r"^v\d+\.\d+\.\d+$")

    def test_vuln_gate_present_in_dockerhub_job(self) -> None:
        job = self.jobs["publish-dockerhub"]
        gate = self._find_vuln_gate(job)
        self.assertEqual(gate["with"]["severity"], "HIGH,CRITICAL")
        self.assertEqual(gate["with"]["exit-code"], "1")
        self.assertEqual(gate["with"]["ignore-unfixed"], "true")
        self.assertEqual(
            gate["with"]["image-ref"],
            "cds/${{ matrix.image.name }}${{ matrix.image.variant != '' && format('-{0}', matrix.image.variant) || '' }}:scan",
        )
        names = [s.get("name") for s in job["steps"]]
        self.assertLess(
            names.index("Gate on HIGH/CRITICAL vulnerabilities before push"),
            names.index("Push image"),
        )

    def test_dockerhub_job_has_id_token_permission_for_keyless_signing(self) -> None:
        perms = self.jobs["publish-dockerhub"]["permissions"]
        self.assertEqual(perms.get("id-token"), "write")

    def test_dockerhub_job_signs_and_attests_by_digest(self) -> None:
        job = self.jobs["publish-dockerhub"]
        push_step = next(s for s in job["steps"] if s.get("id") == "push")
        self.assertIn("$(docker inspect", push_step["run"])
        self.assertIn('echo "digest=$digest" >> "$GITHUB_OUTPUT"', push_step["run"])
        self.assertIn('"$ref:${prefix}sha-${GITHUB_SHA::12}"', push_step["run"])

        for step_name in ("Sign image (keyless)", "Attest SBOM", "Attest provenance"):
            with self.subTest(step=step_name):
                step = next(s for s in job["steps"] if s.get("name") == step_name)
                self.assertIn("steps.push.outputs.digest", step["run"])

    def test_dockerhub_job_verifies_signature_and_attestations(self) -> None:
        job = self.jobs["publish-dockerhub"]
        verify_step = next(
            s
            for s in job["steps"]
            if s.get("name") == "Verify signed image (self-check)"
        )
        verify_run = verify_step["run"]
        self.assertIn("cosign verify \\", verify_run)
        self.assertIn("cosign verify-attestation \\", verify_run)
        self.assertIn("--type cyclonedx", verify_run)
        self.assertIn("--type slsaprovenance", verify_run)
        self.assertIn("steps.push.outputs.digest", verify_run)
        self.assertIn(
            "'^https://github\\.com/${{ github.repository }}/\\.github/workflows/"
            "publish-images\\.yml@${{ github.ref }}$'",
            verify_run,
        )

    def test_dockerhub_job_sbom_and_provenance_are_both_attested(self) -> None:
        job = self.jobs["publish-dockerhub"]
        names = {s.get("name") for s in job["steps"]}
        self.assertIn("Attest SBOM", names)
        self.assertIn("Attest provenance", names)
        sbom_attest = next(s for s in job["steps"] if s.get("name") == "Attest SBOM")
        self.assertIn("--type cyclonedx", sbom_attest["run"])
        provenance_attest = next(
            s for s in job["steps"] if s.get("name") == "Attest provenance"
        )
        self.assertIn("--type slsaprovenance", provenance_attest["run"])

    def test_dockerhub_job_uses_cosign_installer(self) -> None:
        job = self.jobs["publish-dockerhub"]
        uses = [str(s.get("uses", "")) for s in job["steps"]]
        self.assertTrue(any(u.startswith("sigstore/cosign-installer@") for u in uses))

    def test_dockerhub_gate_runs_before_sign_and_push(self) -> None:
        job = self.jobs["publish-dockerhub"]
        names = [s.get("name") for s in job["steps"]]
        gate_idx = names.index("Gate on HIGH/CRITICAL vulnerabilities before push")
        push_idx = names.index("Push image")
        sign_idx = names.index("Sign image (keyless)")
        self.assertLess(gate_idx, push_idx)
        self.assertLess(push_idx, sign_idx)

    def test_sbom_and_provenance_are_both_attested(self) -> None:
        names = {s.get("name") for s in self.publish_steps}
        self.assertIn("Attest SBOM", names)
        self.assertIn("Attest provenance", names)
        sbom_attest = next(
            s for s in self.publish_steps if s.get("name") == "Attest SBOM"
        )
        self.assertIn("--type cyclonedx", sbom_attest["run"])
        provenance_attest = next(
            s for s in self.publish_steps if s.get("name") == "Attest provenance"
        )
        self.assertIn("--type slsaprovenance", provenance_attest["run"])

    def test_image_name_is_lowercased_before_use(self) -> None:
        name_step = next(s for s in self.publish_steps if s.get("id") == "name")
        self.assertIn("tr '[:upper:]' '[:lower:]'", name_step["run"])

    def test_trivy_cli_version_is_pinned_explicitly(self) -> None:
        # trivy-action's own action.yaml bundles a default `version:` input
        # that lags behind the latest Trivy CLI release, and Renovate cannot
        # track that implicit default since it never appears in this repo's
        # own files. Pin `version:` explicitly so the CLI stays current and
        # future bumps are visible to dependency tooling.
        sbom_step = next(
            s for s in self.publish_steps if s.get("name") == "Generate SBOM"
        )
        version = sbom_step.get("with", {}).get("version")
        self.assertIsNotNone(version, "trivy-action step must pin `version:`")
        self.assertRegex(str(version), r"^v\d+\.\d+\.\d+$")

    def test_fixture_recording_does_not_use_always(self) -> None:
        record_step = next(
            s for s in self.publish_steps if s.get("name") == "Record fixture data"
        )
        condition = str(record_step.get("if", ""))
        self.assertNotIn("always()", condition)

    def test_has_scheduled_weekly_rebuild_trigger(self) -> None:
        triggers = self.workflow[_ON_KEY]
        self.assertIn("schedule", triggers)
        cron = triggers["schedule"]
        self.assertEqual(len(cron), 1)
        self.assertRegex(cron[0]["cron"], r"^\d+ \d+ \* \* [0-7]$")

    def test_update_fixture_job_refreshes_digests_after_publish(self) -> None:
        self.assertIn("update-fixture", self.jobs)
        job = self.jobs["update-fixture"]
        self.assertEqual(job["permissions"].get("contents"), "write")
        self.assertIn("publish", job["needs"])
        refresh = next(
            s
            for s in job["steps"]
            if s.get("name") == "Refresh signed-images fixture after successful publish"
        )
        self.assertIn("tests/fixtures/signed-images.json", refresh["run"])
        self.assertIn('repo = entry["repository"]', refresh["run"])
        self.assertIn("entry.get('tagPrefix', '')", refresh["run"])
        self.assertNotIn("matrix.image.variant", refresh["run"])
        self.assertIn("if tagged in tags:", refresh["run"])
        self.assertIn('["docker", "pull", tagged]', refresh["run"])
        self.assertIn(".RepoDigests 0", refresh["run"])

    def test_update_fixture_commits_only_when_digests_changed(self) -> None:
        job = self.jobs["update-fixture"]
        refresh = next(
            s
            for s in job["steps"]
            if s.get("name") == "Refresh signed-images fixture after successful publish"
        )
        self.assertIn("no digest changes", refresh["run"])

    def test_update_fixture_opens_a_pull_request_instead_of_pushing_to_main(
        self,
    ) -> None:
        # main is a protected branch; a direct `git push` to it is rejected
        # (GH006). The refresh must be routed through a pull request.
        job = self.jobs["update-fixture"]
        self.assertEqual(job["permissions"].get("pull-requests"), "write")
        pr_step = next(
            s
            for s in job["steps"]
            if s.get("name") == "Open a pull request if digests changed"
        )
        self.assertTrue(
            str(pr_step.get("uses", "")).startswith("peter-evans/create-pull-request@")
        )
        self.assertEqual(
            pr_step["with"]["add-paths"], "tests/fixtures/signed-images.json"
        )
        self.assertNotEqual(pr_step["with"].get("branch"), "main")
        for step in job["steps"]:
            self.assertNotIn("git push origin", str(step.get("run", "")))

    def test_update_fixture_cannot_retrigger_the_workflow(self) -> None:
        paths = self.workflow[_ON_KEY]["push"]["paths"]
        for path in paths:
            self.assertNotIn("tests/fixtures", path)
            self.assertNotIn("signed-images", path)

    def test_signed_images_fixture_covers_every_published_image(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        fixture_path = repo_root / "tests" / "fixtures" / "signed-images.json"
        self.assertTrue(
            fixture_path.is_file(),
            "tests/fixtures/signed-images.json is missing; refresh it from the "
            "latest publish-images run (see docs/image-signing.md)",
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.assertFalse(
            fixture.get("refreshRequired", True),
            "tests/fixtures/signed-images.json still uses placeholder digests; "
            "refresh it from the latest publish-images run (docs/image-signing.md)",
        )
        fixture_images = fixture.get("images", {})
        images_dir = repo_root / "images"
        published = []
        for entry in sorted(images_dir.iterdir()):
            if not entry.is_dir():
                continue
            if (entry / "Dockerfile").is_file():
                published.append(f"dockerhub-{entry.name}")
                continue
            for variant_dir in entry.iterdir():
                if (
                    not variant_dir.is_dir()
                    or not (variant_dir / "Dockerfile").is_file()
                ):
                    continue
                suffix = "" if variant_dir.name == "base" else f"-{variant_dir.name}"
                published.append(f"dockerhub-{entry.name}{suffix}")
        self.assertTrue(published, "expected at least one published runtime image")
        for entry in fixture_images.values():
            self.assertNotIn(
                "codeberg.org",
                entry["repository"],
                "codeberg.org publish is disabled (quota, #1414); the fixture "
                "tracks Docker Hub, the registry of record",
            )
        for image in published:
            self.assertIn(
                image,
                fixture_images,
                f"signed-images fixture is missing an entry for the published {image}",
            )

    def test_signed_images_fixture_covers_every_dockerhub_published_image(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        fixture = json.loads(
            (repo_root / "tests" / "fixtures" / "signed-images.json").read_text(
                encoding="utf-8"
            )
        )
        entries = {
            (entry["repository"], entry.get("tagPrefix", "")): entry
            for entry in fixture["images"].values()
        }
        expected = []
        for image_dir in sorted((repo_root / "images").iterdir()):
            if (image_dir / "Dockerfile").is_file():
                expected.append((image_dir.name, ""))
                continue
            for variant_dir in sorted(image_dir.iterdir()):
                if variant_dir.is_dir() and (variant_dir / "Dockerfile").is_file():
                    prefix = (
                        "" if variant_dir.name == "base" else f"{variant_dir.name}-"
                    )
                    expected.append((image_dir.name, prefix))
        self.assertTrue(expected)
        for name, prefix in expected:
            key = (f"docker.io/ronaldsoeverein/{name}", prefix)
            self.assertIn(
                key, entries, f"signed-images fixture is missing Docker Hub entry {key}"
            )
            entry = entries[key]
            for flag in ("signed", "provenanceAttested", "sbomAttested"):
                self.assertTrue(entry[flag], f"{key} {flag} must be true")

    def test_signed_images_fixture_covers_default_registry_module_images(self) -> None:
        # Render the real dagster+superset profile with `--image-source
        # registry` (and no explicit config.image.tag/registry overrides)
        # so this checks the image references the renderer actually
        # produces for the default registry configuration, rather than
        # regex-scanning module.yaml's documentation text.
        repo_root = Path(__file__).resolve().parent.parent
        fixture = json.loads(
            (repo_root / "tests" / "fixtures" / "signed-images.json").read_text(
                encoding="utf-8"
            )
        )
        repositories = {entry["repository"] for entry in fixture["images"].values()}

        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text(
                "\n".join(
                    f"{name}=placeholder"
                    for name in (
                        "CDS_POSTGRES_SUPERUSER_PASSWORD",
                        "CDS_ANALYTICS_DB_PASSWORD",
                        "CDS_DAGSTER_DB_PASSWORD",
                        "CDS_SUPERSET_DB_PASSWORD",
                        "CDS_SUPERSET_SECRET_KEY",
                        "CDS_SUPERSET_ADMIN_PASSWORD",
                    )
                ),
                encoding="utf-8",
            )
            profile_path = (
                repo_root
                / "profiles"
                / "local-dagster-postgres-superset"
                / "profile.yaml"
            )
            plan, plan_diags = build_plan(
                str(profile_path), env_file=str(env_file), image_source="registry"
            )
            self.assertIsNotNone(plan)
            self.assertEqual([d for d in plan_diags if d.level == "error"], [])
            compose_yaml, render_diags = render_compose(plan, env_file=str(env_file))
            self.assertEqual([d for d in render_diags if d.level == "error"], [])

        rendered_images = set(
            re.findall(r"docker\.io/ronaldsoeverein/[a-z0-9-]+(?=:)", compose_yaml)
        )
        self.assertTrue(
            rendered_images, "expected at least one rendered Docker Hub image reference"
        )
        for repo in rendered_images:
            self.assertIn(
                repo,
                repositories,
                f"rendered default registry image {repo} has no fixture entry",
            )

    def test_update_fixture_waits_for_both_registries_and_logs_into_dockerhub(
        self,
    ) -> None:
        job = self.jobs["update-fixture"]
        self.assertIn("publish-dockerhub", job["needs"])
        self.assertIn("needs.publish-dockerhub.result == 'success'", job["if"])
        self.assertTrue(
            any(
                s.get("with", {}).get("username") == "ronaldsoeverein"
                and "RONALDSOEVEREIN_LOGIN" in str(s["with"].get("password", ""))
                for s in job["steps"]
            ),
            "update-fixture must log into Docker Hub",
        )

    def test_ghcr_build_tags_alpine_alias_only_for_hardened_variant(self) -> None:
        # Structural guard for the "hardened" -> "alpine-" tag alias
        # (ghcr.io publish job's "Build image for publication" step): a
        # post-merge typo here (e.g. a stray/misplaced conditional) would
        # either silently drop the alias or tag it onto every variant, and
        # a manual trace of the workflow YAML wouldn't catch it in review.
        build_step = next(
            s
            for s in self.publish_steps
            if s.get("name") == "Build image for publication"
        )
        run = build_step["run"]
        self.assertIn('if [ "$variant" = "hardened" ]; then', run)
        self.assertIn(
            'extra_tags=(-t "$ref:alpine-sha-${GITHUB_SHA::12}" -t "$ref:alpine-latest")',
            run,
        )
        self.assertIn(
            '"${extra_tags[@]}"',
            run,
            "build must actually apply extra_tags to docker build",
        )

    def test_ghcr_push_mirrors_the_alpine_alias_build_guard(self) -> None:
        # The push step's "hardened" guard must stay in lockstep with the
        # build step's: pushing a tag build never created (or vice versa,
        # silently never pushing a tag that was built) both leave the
        # registry in a broken/incomplete state.
        push_step = next(s for s in self.publish_steps if s.get("name") == "Push image")
        run = push_step["run"]
        self.assertIn('if [ "$variant" = "hardened" ]; then', run)
        self.assertIn('docker push "$ref:alpine-sha-${GITHUB_SHA::12}"', run)
        self.assertIn('docker push "$ref:alpine-latest"', run)

    def test_dockerhub_version_step_declares_alpine_tag_outputs(self) -> None:
        # alpine_tag/alpine_latest_tag are always declared (even as empty
        # strings for non-hardened variants) -- every downstream step
        # (build, push) branches on `-n "$alpine_tag"`, so a missing output
        # here would surface as a silent no-op alias instead of a clear
        # workflow failure.
        job = self.jobs["publish-dockerhub"]
        version_step = next(s for s in job["steps"] if s.get("id") == "version")
        run = version_step["run"]
        self.assertIn('echo "alpine_tag=${alpine_tag}" >> "$GITHUB_OUTPUT"', run)
        self.assertIn(
            'echo "alpine_latest_tag=${alpine_latest_tag}" >> "$GITHUB_OUTPUT"', run
        )
        self.assertIn(
            'alpine_tag=""', run, "must default to empty for non-hardened variants"
        )
        self.assertIn(
            'alpine_latest_tag=""',
            run,
            "must default to empty for non-hardened variants",
        )
        self.assertIn('if [ "$variant" = "hardened" ]; then', run)
        self.assertIn('alpine_tag="alpine-${base_version}"', run)
        self.assertIn('alpine_latest_tag="alpine-latest"', run)

    @unittest.skipIf(
        sys.platform == "win32" or shutil.which("bash") is None,
        "the Determine version step is a bash script that only ever runs on the "
        "ubuntu-latest publish-dockerhub job; Windows runners have no usable "
        "bash (System32 bash.exe is the WSL stub)",
    )
    def test_dockerhub_version_step_resolves_a_base_version_for_every_image(
        self,
    ) -> None:
        # Regression test for the stalled publish behind #1100/#1101: the
        # restic case read `cut -d= -f3`, but `ARG RESTIC_VERSION=0.19.1` has
        # a single '=', so field 3 was empty and every publish-dockerhub run
        # for restic died with "Failed to determine base version", which
        # skipped update-fixture and left stale (vulnerable) digests in
        # tests/fixtures/signed-images.json for the daily scan to re-flag.
        # Execute the real "Determine version" script per image and require a
        # non-empty tag.
        job = self.jobs["publish-dockerhub"]
        version_step = next(s for s in job["steps"] if s.get("id") == "version")
        run = version_step["run"]
        repo_root = Path(__file__).resolve().parent.parent
        for name in ("dagster", "superset", "dbt", "dlt", "postgres", "restic"):
            with self.subTest(image=name):
                script = run.replace("${{ matrix.image.name }}", name).replace(
                    "${{ matrix.image.variant }}", ""
                )
                with tempfile.TemporaryDirectory() as tmpdir:
                    github_output = Path(tmpdir) / "github_output"
                    env = {**os.environ, "GITHUB_OUTPUT": str(github_output)}
                    result = subprocess.run(
                        ["bash", "-c", script],
                        cwd=repo_root,
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    outputs = dict(
                        line.split("=", 1)
                        for line in github_output.read_text().splitlines()
                    )
                self.assertTrue(
                    outputs.get("tag"),
                    f"image '{name}' produced an empty tag (stderr: {result.stderr})",
                )
                self.assertTrue(outputs.get("latest_tag"))

    def test_dockerhub_build_and_push_gate_alpine_extras_on_version_output(
        self,
    ) -> None:
        # Both the build and push steps must only add the alpine-aliased
        # tags when the version step actually populated alpine_tag (i.e.
        # only for the hardened variant); locking this down catches any of
        # the five new branches (2 in version, 2 in build, 2 in push -- one
        # is shared setup) silently regressing to always/never adding the
        # alias.
        job = self.jobs["publish-dockerhub"]
        build_step = next(
            s for s in job["steps"] if s.get("name") == "Build image for publication"
        )
        build_run = build_step["run"]
        self.assertIn('alpine_tag="${{ steps.version.outputs.alpine_tag }}"', build_run)
        self.assertIn(
            'alpine_latest_tag="${{ steps.version.outputs.alpine_latest_tag }}"',
            build_run,
        )
        self.assertIn('if [ -n "$alpine_tag" ]; then', build_run)
        self.assertIn(
            'extra_tags=(-t "$ref:$alpine_tag" -t "$ref:$alpine_latest_tag")', build_run
        )
        self.assertIn(
            '"${extra_tags[@]}"',
            build_run,
            "build must actually apply extra_tags to docker build",
        )

        push_step = next(s for s in job["steps"] if s.get("name") == "Push image")
        push_run = push_step["run"]
        self.assertIn('alpine_tag="${{ steps.version.outputs.alpine_tag }}"', push_run)
        self.assertIn(
            'alpine_latest_tag="${{ steps.version.outputs.alpine_latest_tag }}"',
            push_run,
        )
        self.assertIn('if [ -n "$alpine_tag" ]; then', push_run)
        self.assertIn('docker push "$ref:$alpine_tag"', push_run)
        self.assertIn('docker push "$ref:$alpine_latest_tag"', push_run)


    def test_woodpecker_pipeline_is_daemonless_and_time_capped(self) -> None:
        # Since #1379 the Woodpecker pipeline must not mount the host docker
        # socket (no volumes:, no docker=true label) and must build with the
        # kaniko executor (daemonless) wrapped in timeout 1800s, publishing
        # via skopeo from the gated docker-archive tar (#1376).
        repo_root = Path(__file__).resolve().parent.parent
        pipeline = (repo_root / ".woodpecker" / "publish-images.yml").read_text(
            encoding="utf-8"
        )
        doc = yaml.safe_load(pipeline)
        self.assertNotIn("volumes", doc)
        self.assertNotIn("labels", doc)
        self.assertNotIn("docker build", pipeline)
        self.assertNotIn("/var/run/docker.sock", pipeline)
        # digest-pinned since #1425 (mutable tag caused a mixed rootfs);
        # repo moved to ghcr.io/osscontainertools/kaniko (#1409)
        self.assertIn("ghcr.io/osscontainertools/kaniko@sha256:", pipeline)
        self.assertNotIn("executor:v1.24.0-debug", pipeline)
        self.assertIn("timeout 1800s scripts/ci/kaniko-build.sh", pipeline)
        self.assertIn("--no-push --tar-path", pipeline)
        # gate runs on the tar BEFORE pushing; publishing is a skopeo copy
        # from the docker-archive (no docker-daemon: transport)
        self.assertIn("--input", pipeline)
        self.assertIn('skopeo copy "docker-archive:', pipeline)
        self.assertNotIn("docker-daemon:", pipeline)
        # skopeo login and cosign must share one auth file (DOCKER_CONFIG):
        # otherwise cosign signs anonymously and codeberg.org answers
        # 401 reqPackageAccess on the signature blob upload (pipeline 326)
        self.assertEqual(pipeline.count("export DOCKER_CONFIG="), 2)

    def test_woodpecker_gate_prunes_old_sha_tags_before_push(self) -> None:
        # Pipeline 399 failed at the skopeo copy push with
        # 413 enforcePackagesQuota: the org's container-package quota on
        # codeberg.org filled up because old sha-* tags were never pruned.
        # The gate-publish-codeberg step must list the repo's tags, keep the
        # newest KEEP_SHA_TAGS per sha family plus the tag it is about to
        # push (the one pinned by digest in tests/fixtures/signed-images.json)
        # and skopeo-delete the rest — before the first push, and never
        # touching *-latest tags.
        repo_root = Path(__file__).resolve().parent.parent
        pipeline = (repo_root / ".woodpecker" / "publish-images.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("KEEP_SHA_TAGS=1", pipeline)  # keep only the newest sha tag per family: the live set must fit the org quota (pipeline 414)
        self.assertIn("prune_sha_tags() {", pipeline)
        self.assertIn("skopeo list-tags", pipeline)
        self.assertIn("skopeo delete", pipeline)
        # only sha-* families are pruned (never *-latest): the tag filter
        # selects on the family prefix, and the two call sites pass the
        # base and alpine sha families with the about-to-push tag as keep
        self.assertIn("select(startswith($$fam))", pipeline)
        self.assertIn('prune_sha_tags "$${prefix}sha-" "$${prefix}sha-$${sha12}"', pipeline)
        self.assertIn('prune_sha_tags "alpine-sha-" "alpine-sha-$${sha12}"', pipeline)
        # pruning happens in gate-publish-codeberg only, before the first push
        self.assertEqual(pipeline.count("prune_sha_tags() {"), 1)
        self.assertLess(
            pipeline.index("prune_sha_tags \""),
            pipeline.index('retry_push skopeo copy "docker-archive:'),
            "tag pruning must run before the first skopeo copy push",
        )
        # the step shell is busybox ash (/bin/sh): no <<< here-strings, or the
        # prune block dies with "syntax error: unexpected redirection"
        # (pipeline 406)
        self.assertNotIn("<<<", pipeline.replace("no <<< here-strings", ""))
        # the Created timestamp must be space-stripped before sorting, or a
        # zero Created ("0001-01-01 00:00:00 +0000 UTC") breaks the awk split
        # and the prune deletes a mangled tag (pipeline 417)
        self.assertIn("tr -d ' '", pipeline)

    def test_codeberg_publish_disabled_dockerhub_is_registry_of_record(self) -> None:
        # The codeberg.org org package quota is exhausted (413
        # enforcePackagesQuota, pipelines 399/412/414/417/420), so the
        # codeberg.org push+sign must be disabled by default and
        # publish-dockerhub must push the gated docker-archive tar straight
        # to docker.io instead of copying from codeberg.org.
        repo_root = Path(__file__).resolve().parent.parent
        doc = yaml.safe_load(
            (repo_root / ".woodpecker" / "publish-images.yml").read_text(encoding="utf-8")
        )
        gate = next(s for s in doc["steps"] if s.get("name") == "gate-publish-codeberg")
        self.assertEqual(gate["environment"].get("PUBLISH_CODEBERG"), "false")
        gate_cmd = gate["commands"][0]
        self.assertIn('if [ "$${PUBLISH_CODEBERG:-false}" = "true" ]; then', gate_cmd)
        # the trivy gate must stay unconditional (outside the if)
        self.assertLess(gate_cmd.index("trivy image --quiet --input"),
                        gate_cmd.index('if [ "$${PUBLISH_CODEBERG'))
        dh = next(s for s in doc["steps"] if s.get("name") == "publish-dockerhub")
        dh_cmd = dh["commands"][0]
        self.assertNotIn("src_ref", dh_cmd)
        self.assertNotIn("codeberg_token", yaml.dump(dh["environment"]))
        self.assertIn('skopeo copy "docker-archive:$$scan_tar" "docker://$$ref:', dh_cmd)


class PublishImagesUpdateFixtureWorkflowTest(unittest.TestCase):
    """Guard for issue #1397: the update-fixture step of
    .woodpecker/publish-images-update-fixture.yml runs a python3 heredoc, but
    each Woodpecker step starts a fresh container from quay.io/skopeo/stable,
    which has no python3 on PATH — pipeline #333 died with exit 127
    ("python3: command not found"). The step must install python3 (and the
    git/jq/curl it also uses) before running the heredoc."""

    def setUp(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        pipeline_path = (
            repo_root / ".woodpecker" / "publish-images-update-fixture.yml"
        )
        self.doc = yaml.safe_load(pipeline_path.read_text(encoding="utf-8"))
        self.step = next(
            s for s in self.doc["steps"] if s.get("name") == "update-fixture"
        )
        self.commands = [str(c) for c in self.step["commands"]]

    def test_update_fixture_step_installs_python3_before_the_heredoc(self) -> None:
        heredoc_idx = next(
            i for i, c in enumerate(self.commands) if "python3 - <<'PY'" in c
        )
        install_idx = next(
            (
                i
                for i, c in enumerate(self.commands)
                if c.startswith("apk add") and "python3" in c
            ),
            None,
        )
        self.assertIsNotNone(
            install_idx,
            "update-fixture step must install python3 via apk add (#1397)",
        )
        # the step image is UBI-based (no apk): the apk line must be non-fatal,
        # otherwise the step dies with "apk: command not found" before the
        # microdnf install runs (pipeline 423)
        self.assertIn("|| true", self.commands[install_idx])
        self.assertLess(
            install_idx,
            heredoc_idx,
            "python3 must be installed before the python3 heredoc runs",
        )
        # the step also shells out to bash (pipefail), git, jq and curl
        # (fixture commit, PR lookup) — those must be installed in the same
        # fresh container
        for tool in ("bash", "git", "jq", "curl"):
            self.assertIn(
                tool,
                self.commands[install_idx],
                f"update-fixture step must also install {tool} (#1397)",
            )

    def test_update_fixture_step_verifies_tool_availability(self) -> None:
        heredoc_idx = next(
            i for i, c in enumerate(self.commands) if "python3 - <<'PY'" in c
        )
        checks = [
            i
            for i, c in enumerate(self.commands)
            if c.startswith("command -v") and "python3" in c and "skopeo" in c
        ]
        self.assertTrue(
            checks, "update-fixture step must verify skopeo/python3 availability"
        )
        # bash is needed for `set -euo pipefail` in the heredoc blocks
        self.assertIn(
            "bash",
            self.commands[max(checks)],
            "command -v must also verify bash (pipefail) (#1397)",
        )
        self.assertLess(
            max(checks), heredoc_idx, "tool check must run before the heredoc"
        )

    def test_update_fixture_skips_codeberg_entries_when_publish_disabled(
        self,
    ) -> None:
        # Issue #1428: with the codeberg.org publish disabled
        # (PUBLISH_CODEBERG=false in publish-images.yml) no new tags land
        # there, so a skopeo inspect of a codeberg.org fixture entry fails
        # with "manifest unknown" and kills the pipeline. The step must skip
        # codeberg.org entries with a clear message instead.
        self.assertEqual(self.step["environment"].get("PUBLISH_CODEBERG"), "false")
        heredoc = next(c for c in self.commands if "python3 - <<'PY'" in c)
        self.assertIn(
            'os.environ.get("PUBLISH_CODEBERG", "false") == "true"', heredoc
        )
        self.assertIn('repo.startswith("codeberg.org/")', heredoc)
        skip_idx = heredoc.index('repo.startswith("codeberg.org/")')
        inspect_idx = heredoc.index("skopeo", skip_idx)
        self.assertLess(
            skip_idx,
            inspect_idx,
            "codeberg.org entries must be skipped before the skopeo inspect",
        )
        self.assertIn("skipping", heredoc)
        # the codeberg.org skopeo login must be conditional on PUBLISH_CODEBERG
        # too — a login is harmless, but an inspect against a registry that
        # receives no new tags is what fails
        login_block = next(
            c
            for c in self.commands
            if "skopeo login" in c and "codeberg.org" in c
        )
        self.assertIn('if [ "$${PUBLISH_CODEBERG:-false}" = "true" ]; then', login_block)

    def test_update_fixture_creates_pr_via_rest_api_not_the_fj_binary(self) -> None:
        # Issue #1442 / pipeline #485: the fj release binary is dynamically
        # linked against libssl.so.3, which the skopeo/stable UBI image does
        # not provide — the step died with exit 127 at `fj pr create`. PR
        # creation must go through the curl-based fj_post helper instead.
        # ignore comment lines: they may mention `fj pr create` when explaining
        # why the fj binary must not be invoked
        code = "\n".join(
            line
            for line in "\n".join(self.commands).splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn(
            "fj pr create",
            code,
            "update-fixture must not invoke the fj binary (pipeline #485, issue #1442)",
        )
        pr_block = next(c for c in self.commands if "pulls?state=open" in c)
        self.assertIn('fj_post "repos/$$FORGEJO_REPOSITORY/pulls"', pr_block)
        self.assertIn("jq -n", pr_block)


class VersionBumpWorkflowTest(unittest.TestCase):
    """Guard for issue #1442: .woodpecker/version-bump.yml must create its PR
    via the curl-based fj_post helper, not the fj binary (which needs
    libssl.so.3 that a step image may not provide — pipeline #485)."""

    def test_pr_creation_uses_rest_api_not_the_fj_binary(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        pipeline = (
            repo_root / ".woodpecker" / "version-bump.yml"
        ).read_text(encoding="utf-8")
        code = "\n".join(
            line
            for line in pipeline.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("fj pr create", code)
        self.assertIn('fj_post "repos/$$FORGEJO_REPOSITORY/pulls"', pipeline)


if __name__ == "__main__":
    unittest.main()
