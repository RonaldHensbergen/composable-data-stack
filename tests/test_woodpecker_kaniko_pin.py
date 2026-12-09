"""The kaniko executor step image must be pinned by digest in every Woodpecker
build pipeline: the mutable ``v1.24.0-debug`` tag let shared agents run a
mismatched executor whose own (trixie-built) libs leaked into the unpacked
bookworm base and broke ``apt-get upgrade`` with GLIBC_2.38/2.39 errors
(issue #1425)."""

import unittest
from pathlib import Path

import yaml

# gcr.io/kaniko-project/executor:v1.24.0-debug, multi-arch index digest
KANIKO_V1240_DEBUG_INDEX = (
    "sha256:2562c4fe551399514277ffff7dcca9a3b1628c4ea38cb017d7286dc6ea52f4cd"
)

_BUILD_PIPELINES = [
    "docker-smoke-test.yml",
    "image-security-scan.yml",
    "publish-images.yml",
    "k8s-e2e-vm.yml",
]


class WoodpeckerKanikoPinTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent
        self.woodpecker = self.repo_root / ".woodpecker"

    def test_every_build_pipeline_pins_the_executor_by_digest(self) -> None:
        for name in _BUILD_PIPELINES:
            with self.subTest(pipeline=name):
                pipeline = (self.woodpecker / name).read_text(encoding="utf-8")
                doc = yaml.safe_load(pipeline)
                images = [
                    step.get("image", "")
                    for step in doc.get("steps", [])
                    if isinstance(step, dict)
                ]
                kaniko_images = [i for i in images if "kaniko-project/executor" in i]
                self.assertEqual(
                    len(kaniko_images),
                    1,
                    f"{name}: expected exactly one kaniko executor step image",
                )
                self.assertEqual(
                    kaniko_images[0],
                    f"gcr.io/kaniko-project/executor@{KANIKO_V1240_DEBUG_INDEX}",
                )

    def test_no_mutable_kaniko_tag_remains_in_woodpecker(self) -> None:
        for path in sorted(self.woodpecker.glob("*.yml")):
            with self.subTest(pipeline=path.name):
                pipeline = path.read_text(encoding="utf-8")
                self.assertNotIn("kaniko-project/executor:v", pipeline)


if __name__ == "__main__":
    unittest.main()
