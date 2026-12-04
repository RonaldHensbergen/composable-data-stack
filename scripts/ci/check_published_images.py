#!/usr/bin/env python3
"""Check that published `repo@digest` image refs still exist in their registry.

The nightly image-security-scan and trivyignore-audit cron jobs scan the
digests pinned in tests/fixtures/signed-images.json. When the published image
has been garbage-collected (or publish-images is failing, see #1379/#1384),
trivy only reports `MANIFEST_UNKNOWN` and the job fails with a generic
"possible transient scan error". This pre-check distinguishes that case up
front with a clear message.

Usage:
    check_published_images.py [--fixture FILE] [--registry-override HOST=BASE_URL]
                              [REF ...]

REF is `registry.host/namespace/name@sha256:...`. With --fixture, refs are
taken from every entry in the signed-images fixture instead.

Output: one line per ref — `OK <ref>`, `MISSING <ref>` or `UNKNOWN <ref> (<err>)`.

Exit status:
    0  every ref exists
    3  at least one ref is missing (404 / MANIFEST_UNKNOWN)
    2  no missing ref, but at least one check was inconclusive (network error,
       auth problem, ...) — callers should fall through to the real scan
    1  usage error
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_INCONCLUSIVE = 2
EXIT_MISSING = 3

_REF_RE = re.compile(r"^(?P<host>[^/]+)/(?P<repo>.+)@(?P<digest>sha256:[0-9a-f]{64})$")
_BEARER_RE = re.compile(r'Bearer\s+(.*)', re.IGNORECASE)


def parse_ref(ref: str) -> tuple[str, str, str] | None:
    """Split `host/repo@sha256:...` into (host, repo, digest); None if invalid."""
    match = _REF_RE.match(ref.strip())
    if not match:
        return None
    return match.group("host"), match.group("repo"), match.group("digest")


def _request(url: str, headers: dict[str, str], timeout: float) -> tuple[int, Message, bytes]:
    # scheme is restricted to http(s) by _check_url in the caller
    req = urllib.request.Request(url, headers={**headers, "User-Agent": "cds-ci/1.0"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as err:
        code, headers, body = err.code, err.headers, err.read()
        err.close()
        return code, headers, body


def _check_url(url: str) -> str | None:
    """Return an error string unless url is a plain http(s) URL."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return f"unsupported URL scheme {parsed.scheme!r}"
    return None


def _bearer_token(www_authenticate: str, timeout: float) -> str | None:
    """Fetch an anonymous pull token from the realm in a WWW-Authenticate header."""
    match = _BEARER_RE.match(www_authenticate.strip())
    if not match:
        return None
    params = dict(
        part.split("=", 1) for part in match.group(1).split(",") if "=" in part
    )
    realm = params.get("realm", "").strip('"')
    if not realm:
        return None
    query = {}
    if params.get("service"):
        query["service"] = params["service"].strip('"')
    if params.get("scope"):
        query["scope"] = params["scope"].strip('"')
    url = realm + ("?" if "?" not in realm else "&") + urllib.parse.urlencode(query)
    url_error = _check_url(url)
    if url_error:
        return None
    try:
        status, _, body = _request(url, {}, timeout)
    except (urllib.error.URLError, OSError):
        return None
    if status != 200:
        return None
    try:
        return json.loads(body.decode("utf-8")).get("token") or json.loads(
            body.decode("utf-8")
        ).get("access_token")
    except (ValueError, UnicodeDecodeError):
        return None


def check_ref(
    ref: str,
    registry_overrides: dict[str, str],
    timeout: float = 15.0,
) -> str:
    """Return 'ok', 'missing' or 'unknown: <reason>' for one image ref."""
    parsed = parse_ref(ref)
    if parsed is None:
        return f"unknown: invalid image ref {ref!r}"
    host, repo, digest = parsed
    base = registry_overrides.get(host, f"https://{host}")
    url = f"{base}/v2/{repo}/manifests/{digest}"
    url_error = _check_url(url)
    if url_error:
        return f"unknown: {url_error}"
    headers = {"Accept": MANIFEST_ACCEPT}
    try:
        status, resp_headers, body = _request(url, headers, timeout)
        # HTTPMessage.get() is case-insensitive: over HTTP/2 registries send
        # the header lowercase (www-authenticate), which broke the token flow
        # when looked up case-sensitively (#1384 follow-up).
        if status == 401 and resp_headers.get("WWW-Authenticate"):
            token = _bearer_token(resp_headers.get("WWW-Authenticate", ""), timeout)
            if token:
                status, _, body = _request(
                    url, {**headers, "Authorization": f"Bearer {token}"}, timeout
                )
        if status == 200:
            return "ok"
        if status == 404 or b"MANIFEST_UNKNOWN" in body:
            return "missing"
        if status == 401:
            return f"unknown: registry {host} returned 401 (auth required)"
        return f"unknown: HTTP {status} from {host}"
    except (urllib.error.URLError, OSError) as err:
        return f"unknown: {err}"


def fixture_refs(fixture_path: Path) -> tuple[list[str], int]:
    """Build `repository@digest` refs for every image in the signed-images fixture.

    Returns (refs, inconclusive) where inconclusive counts fixture entries
    that lack a repository or digest and therefore cannot be checked.
    """
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    refs = []
    inconclusive = 0
    for key, entry in sorted(fixture.get("images", {}).items()):
        repo = entry.get("repository")
        digest = entry.get("digest")
        if not repo or not digest:
            inconclusive += 1
            print(f"UNKNOWN cds-{key}: fixture entry lacks repository/digest")
            continue
        refs.append(f"{repo}@{digest}")
    return refs, inconclusive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that published repo@digest image refs exist in their registry."
    )
    parser.add_argument("refs", nargs="*", help="registry.host/repo@sha256:... refs")
    parser.add_argument(
        "--fixture",
        type=Path,
        default=None,
        help="read refs from a signed-images fixture JSON instead of REF args",
    )
    parser.add_argument(
        "--registry-override",
        action="append",
        default=[],
        metavar="HOST=BASE_URL",
        help="replace https://HOST with BASE_URL (repeatable; used by tests)",
    )
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)

    overrides: dict[str, str] = {}
    for item in args.registry_override:
        host, sep, base = item.partition("=")
        if not sep or not host or not base:
            print(f"invalid --registry-override {item!r}, expected HOST=BASE_URL", file=sys.stderr)
            return EXIT_USAGE
        overrides[host] = base.rstrip("/")

    refs = list(args.refs)
    inconclusive = 0
    if args.fixture is not None:
        fixture_ref_list, fixture_inconclusive = fixture_refs(args.fixture)
        refs.extend(fixture_ref_list)
        inconclusive += fixture_inconclusive
    if not refs:
        print("no refs to check (pass REF args or --fixture)", file=sys.stderr)
        return EXIT_USAGE

    missing = 0
    for ref in refs:
        result = check_ref(ref, overrides, timeout=args.timeout)
        if result == "ok":
            print(f"OK {ref}")
        elif result == "missing":
            missing += 1
            print(f"MISSING {ref}")
        else:
            inconclusive += 1
            print(f"UNKNOWN {ref} ({result})")
    if missing:
        return EXIT_MISSING
    if inconclusive:
        return EXIT_INCONCLUSIVE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
