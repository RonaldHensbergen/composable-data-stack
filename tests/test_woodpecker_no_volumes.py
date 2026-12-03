"""Guard for issue #1379: no Woodpecker pipeline may mount host devices via
`volumes:` (the host docker socket needs the server-side Trusted > Volumes
flag, which repo admins cannot set on ci.codeberg.org). Builds are daemonless
(kaniko); VMs run qemu directly in the step container."""

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WOODPECKER_DIR = REPO_ROOT / ".woodpecker"


class NoVolumesGuardTest(unittest.TestCase):
    def test_no_pipeline_mounts_volumes_or_docker_socket(self):
        pipelines = sorted(WOODPECKER_DIR.glob("*.yml"))
        self.assertTrue(pipelines, "no .woodpecker pipelines found")
        for path in pipelines:
            with self.subTest(pipeline=path.name):
                text = path.read_text(encoding="utf-8")
                doc = yaml.safe_load(text)
                self.assertNotIn(
                    "volumes", doc, f"{path.name} must not use volumes: (#1379)"
                )
                self.assertNotIn(
                    "/var/run/docker.sock",
                    text,
                    f"{path.name} must not reference the host docker socket (#1379)",
                )


if __name__ == "__main__":
    unittest.main()
