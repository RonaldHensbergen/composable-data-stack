import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_published_images", REPO_ROOT / "scripts" / "ci" / "check_published_images.py"
)
check_published_images = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check_published_images
_spec.loader.exec_module(check_published_images)

DIGEST_PRESENT = "sha256:" + "a" * 64
DIGEST_GONE = "sha256:" + "b" * 64


class StubRegistryHandler(BaseHTTPRequestHandler):
    """Minimal OCI registry stub: anonymous Bearer token flow, one present
    and one missing manifest."""

    def log_message(self, *args):  # keep test output clean
        pass

    def _send(self, status, body=b"{}", headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _challenge(self):
        port = self.server.server_port
        return {
            "WWW-Authenticate": (
                f'Bearer realm="http://127.0.0.1:{port}/v2/token",'
                'service="stub",scope="repository:ns/img:pull"'
            )
        }

    def do_GET(self):
        if self.path == "/v2/":
            self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', self._challenge())
        elif self.path.startswith("/v2/token"):
            self._send(200, json.dumps({"token": "stub-token"}).encode())
        elif self.path.startswith("/v2/ns/img/manifests/"):
            if self.headers.get("Authorization") != "Bearer stub-token":
                self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', self._challenge())
            elif self.path.endswith(DIGEST_PRESENT):
                self._send(200, b'{"schemaVersion":2}', {"Docker-Content-Digest": DIGEST_PRESENT})
            else:
                self._send(
                    404,
                    json.dumps({"errors": [{"code": "MANIFEST_UNKNOWN"}]}).encode(),
                )
        else:
            self._send(404, b"{}")


class LowercaseChallengeRegistryHandler(StubRegistryHandler):
    """Same stub, but sends the challenge header lowercase (`www-authenticate`),
    as registries do over HTTP/2 — the token flow must still work."""

    def _challenge(self):
        port = self.server.server_port
        return {
            "www-authenticate": (
                f'Bearer realm="http://127.0.0.1:{port}/v2/token",'
                'service="stub",scope="repository:ns/img:pull"'
            )
        }


class CheckPublishedImagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StubRegistryHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.overrides = {"registry.example": cls.base_url}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()

    def test_parse_ref(self):
        self.assertEqual(
            check_published_images.parse_ref(f"registry.example/ns/img@{DIGEST_PRESENT}"),
            ("registry.example", "ns/img", DIGEST_PRESENT),
        )
        self.assertIsNone(check_published_images.parse_ref("registry.example/ns/img:latest"))
        self.assertIsNone(check_published_images.parse_ref("no-digest-here"))

    def test_present_ref_is_ok_via_anonymous_token_flow(self):
        result = check_published_images.check_ref(
            f"registry.example/ns/img@{DIGEST_PRESENT}", self.overrides
        )
        self.assertEqual(result, "ok")

    def test_missing_ref_is_missing(self):
        result = check_published_images.check_ref(
            f"registry.example/ns/img@{DIGEST_GONE}", self.overrides
        )
        self.assertEqual(result, "missing")

    def test_lowercase_www_authenticate_header_still_triggers_token_flow(self):
        # HTTP/2 registries (e.g. codeberg.org) send the header lowercase;
        # a case-sensitive lookup would leave the request at 401 and misclassify
        # a missing manifest as inconclusive instead of missing (#1384).
        server = ThreadingHTTPServer(("127.0.0.1", 0), LowercaseChallengeRegistryHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            overrides = {"registry.example": base}
            self.assertEqual(
                check_published_images.check_ref(
                    f"registry.example/ns/img@{DIGEST_PRESENT}", overrides
                ),
                "ok",
            )
            self.assertEqual(
                check_published_images.check_ref(
                    f"registry.example/ns/img@{DIGEST_GONE}", overrides
                ),
                "missing",
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_unreachable_registry_is_inconclusive_not_missing(self):
        result = check_published_images.check_ref(
            f"down.example/ns/img@{DIGEST_PRESENT}",
            {"down.example": "http://127.0.0.1:1"},
            timeout=2.0,
        )
        self.assertTrue(result.startswith("unknown:"), result)

    def test_main_exit_codes(self):
        ok = f"registry.example/ns/img@{DIGEST_PRESENT}"
        gone = f"registry.example/ns/img@{DIGEST_GONE}"
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "signed-images.json"
            fixture.write_text(
                json.dumps(
                    {
                        "images": {
                            "cds-present": {
                                "repository": "registry.example/ns/img",
                                "digest": DIGEST_PRESENT,
                            },
                            "cds-gone": {
                                "repository": "registry.example/ns/img",
                                "digest": DIGEST_GONE,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            rc_all_ok = check_published_images.main(
                [ok, "--registry-override", f"registry.example={self.base_url}"]
            )
            self.assertEqual(rc_all_ok, check_published_images.EXIT_OK)
            rc_missing = check_published_images.main(
                [ok, gone, "--registry-override", f"registry.example={self.base_url}"]
            )
            self.assertEqual(rc_missing, check_published_images.EXIT_MISSING)
            rc_fixture = check_published_images.main(
                ["--fixture", str(fixture), "--registry-override", f"registry.example={self.base_url}"]
            )
            self.assertEqual(rc_fixture, check_published_images.EXIT_MISSING)
            rc_inconclusive = check_published_images.main(
                [f"down.example/ns/img@{DIGEST_PRESENT}",
                 "--registry-override", "down.example=http://127.0.0.1:1", "--timeout", "2"]
            )
            self.assertEqual(rc_inconclusive, check_published_images.EXIT_INCONCLUSIVE)
            rc_usage = check_published_images.main([])
            self.assertEqual(rc_usage, check_published_images.EXIT_USAGE)
            bad_fixture = Path(tmp) / "bad-fixture.json"
            bad_fixture.write_text(
                json.dumps({"images": {"cds-broken": {"repository": "registry.example/ns/img"}}}),
                encoding="utf-8",
            )
            rc_bad_entry = check_published_images.main(
                ["--fixture", str(bad_fixture),
                 "--registry-override", f"registry.example={self.base_url}"]
            )
            # no checkable refs at all -> usage error
            self.assertEqual(rc_bad_entry, check_published_images.EXIT_USAGE)
            rc_mixed = check_published_images.main(
                [ok, "--fixture", str(bad_fixture),
                 "--registry-override", f"registry.example={self.base_url}"]
            )
            # one uncheckable fixture entry -> inconclusive, not missing
            self.assertEqual(rc_mixed, check_published_images.EXIT_INCONCLUSIVE)


class WoodpeckerScanGuardsTest(unittest.TestCase):
    """The Woodpecker cron pipelines must fail with a distinct message when a
    pinned digest is missing from the registry, not a generic transient-scan
    error (#1384)."""

    def test_image_security_scan_prechecks_digest_and_classifies_trivy_errors(self):
        pipeline = (REPO_ROOT / ".woodpecker" / "image-security-scan.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("scripts/ci/check_published_images.py", pipeline)
        self.assertIn("MANIFEST_UNKNOWN", pipeline)
        self.assertIn('trivy-$${file_key}.err', pipeline)
        self.assertIn("#1384", pipeline)

    def test_trivyignore_audit_prechecks_fixture(self):
        pipeline = (REPO_ROOT / ".woodpecker" / "trivyignore-audit.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "scripts/ci/check_published_images.py --fixture tests/fixtures/signed-images.json",
            pipeline,
        )
        self.assertIn("#1384", pipeline)


if __name__ == "__main__":
    unittest.main()
