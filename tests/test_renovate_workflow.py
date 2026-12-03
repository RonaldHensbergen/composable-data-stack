"""Tests for the Renovate-on-Codeberg Woodpecker pipeline
(.woodpecker/renovate.yml, issue #1380): cron/manual only (never
PR-gating), pinned image matching the renovate self-pin in
.woodpecker/ci.yml, Forgejo platform against the codeberg.org API,
authenticated with the existing codeberg_token secret. No docker or
agent labels — it runs on the shared Woodpecker agents."""

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".woodpecker" / "renovate.yml"
CI = REPO_ROOT / ".woodpecker" / "ci.yml"


class RenovateWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.doc = yaml.safe_load(WORKFLOW.read_text())

    def test_opt_in_only_cron_and_manual(self):
        when = self.doc["when"]
        events = set()
        crons = []
        for entry in when:
            if isinstance(entry, str):
                events.add(entry)
            else:
                events.add(entry["event"])
                if entry["event"] == "cron":
                    crons.append(entry["cron"])
        self.assertNotIn("push", events)
        self.assertNotIn("pull_request", events)
        self.assertEqual(events, {"manual", "cron"})
        self.assertEqual(crons, ["renovate-weekly"])

    def test_single_step_pinned_image_matching_ci_selfpin(self):
        steps = self.doc["steps"]
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step["name"], "renovate")
        ci_text = CI.read_text()
        m = re.search(r"--package renovate@(\d+\.\d+\.\d+)", ci_text)
        self.assertIsNotNone(m, "ci.yml lost its renovate self-pin")
        self.assertEqual(step["image"], f"renovate/renovate:{m.group(1)}")

    def test_forgejo_platform_and_token_secret(self):
        env = self.doc["steps"][0]["environment"]
        self.assertEqual(env["RENOVATE_PLATFORM"], "forgejo")
        self.assertEqual(env["RENOVATE_ENDPOINT"], "https://codeberg.org/api/v1")
        self.assertEqual(env["RENOVATE_TOKEN"], {"from_secret": "codeberg_token"})
        self.assertEqual(env["RENOVATE_ONBOARDING"], "false")
        # Local runs do not derive the repo from the git remote, so the
        # repository must be pinned via autodiscover + filter (otherwise the
        # run reports "No repositories found", or scans every repo the
        # token can see without the filter).
        self.assertEqual(env["RENOVATE_AUTODISCOVER"], "true")
        self.assertEqual(
            env["RENOVATE_AUTODISCOVER_FILTER"],
            "composable-data-stack/composable-data-stack",
        )

    def test_runs_on_shared_agents(self):
        self.assertNotIn("labels", self.doc)
        self.assertNotIn("volumes", self.doc)


if __name__ == "__main__":
    unittest.main()
