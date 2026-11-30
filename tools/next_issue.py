#!/usr/bin/env python3
"""Fetch the next issue from the Composable Data Stack Roadmap project.

Implements the "next issue" rule from AGENTS.md: pick the open issue with the
lowest `Order` value in the roadmap project, skipping:

- items with project status `Done` or `In Progress`,
- issues that already have an open PR linked (connected or cross-referenced),
- issues that are assigned to someone,
- parent issues: anything with sub-issues or a task list in its body.

Dual backend (see docs/ci-codeberg.md, tracking issue #1374):

- GitHub (default): GitHub Project "Composable Data Stack Roadmap"
  (project 1, owner RonaldHensbergen) via the `gh` CLI.
- Codeberg/Forgejo (when FORGEJO_API_URL is set, e.g.
  https://codeberg.org/api/v1): the label-backed roadmap project — issues
  labelled `roadmap-project`, with `order:<n>` and `status:<value>` labels —
  read through the Forgejo REST API via scripts/forgejo_rest.py. The repo is
  public, so this works anonymously; set FORGEJO_TOKEN for private repos.

Usage:
    next_issue.py                 print the next pickable issue
    next_issue.py --json          same, as JSON
    next_issue.py --all           list all candidates in Order, with status
    next_issue.py --skip-first N  skip the first N pickable issues and print
                                  the (N+1)-th

GitHub mode requires the `gh` CLI, authenticated against the repository.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

OWNER = "RonaldHensbergen"
REPO = "RonaldHensbergen/composable-data-stack"
PROJECT_NUMBER = 1

# Forgejo mode: set FORGEJO_API_URL (and optionally FORGEJO_REPOSITORY /
# FORGEJO_TOKEN) to read the label-backed roadmap project on Codeberg.
FORGEJO_MODE = bool(os.environ.get("FORGEJO_API_URL"))
if FORGEJO_MODE:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import forgejo_rest

# Label-backed roadmap project on Codeberg (see .forgejo/lib/api.sh).
PROJECT_LABEL = "roadmap-project"
ORDER_PREFIX = "order:"
STATUS_PREFIX = "status:"
DEFAULT_FORGEJO_REPO = "composable-data-stack/composable-data-stack"

BLOCKED_STATUSES = {"done", "in progress"}
TASK_LIST_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]", re.MULTILINE)
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def sanitize_untrusted_text(value: str) -> str:
    """Return a single-line, control-char-neutralized string for safe terminal display."""
    text = value.replace("\r", "\\r").replace("\n", "\\n")
    text = CONTROL_CHARS_RE.sub("", text)
    return text


GH = shutil.which("gh") or "gh"


def gh(*args: str) -> str:
    result = subprocess.run(  # nosec B603  # noqa: S603
        [GH, *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def fetch_project_items() -> list[dict]:
    if FORGEJO_MODE:
        return fetch_project_items_forgejo()
    out = gh(
        "project", "item-list", str(PROJECT_NUMBER),
        "--owner", OWNER, "--limit", "200", "--format", "json",
    )
    items = json.loads(out).get("items", [])
    issues = []
    for item in items:
        content = item.get("content") or {}
        number = content.get("number")
        if not number or content.get("type") != "Issue":
            continue
        issues.append({
            "number": number,
            "title": content.get("title", ""),
            "url": content.get("url", ""),
            "body": content.get("body") or "",
            "labels": item.get("labels", []),
            "milestone": (item.get("milestone") or {}).get("title", ""),
            "order": item.get("order"),
            "status": item.get("status", ""),
        })
    issues.sort(key=lambda i: i["order"] if i["order"] is not None else float("inf"))
    return issues


def _forgejo_repo() -> str:
    return forgejo_rest.repo() or DEFAULT_FORGEJO_REPO


def _forgejo_pages(path: str) -> list:
    """Yield every item of a paginated Forgejo list endpoint (limit=50)."""
    page = 1
    while True:
        batch = forgejo_rest.get(f"{path}&limit=50&page={page}" if "?" in path
                                 else f"{path}?limit=50&page={page}")
        if not batch:
            return
        yield from batch
        if len(batch) < 50:
            return
        page += 1


def fetch_project_items_forgejo() -> list[dict]:
    """Label-backed roadmap project: issues labelled `roadmap-project`, with
    `order:<n>` / `status:<value>` labels, via the Forgejo REST API.

    The `labels` query param is not reliable for name-based filtering on
    Forgejo, so all issues are paginated and filtered client-side."""
    slug = _forgejo_repo()
    issues = []
    for it in _forgejo_pages(f"repos/{slug}/issues?state=all&type=issues"):
        names = [l.get("name", "") for l in it.get("labels", [])]
        if PROJECT_LABEL not in names:
            continue
        order = None
        status = ""
        for name in names:
            if name.startswith(ORDER_PREFIX):
                try:
                    order = int(name[len(ORDER_PREFIX):])
                except ValueError:
                    pass
            elif name.startswith(STATUS_PREFIX):
                status = name[len(STATUS_PREFIX):]
        issues.append({
            "number": it["number"],
            "title": it.get("title", ""),
            "url": it.get("html_url", ""),
            "body": it.get("body") or "",
            "labels": names,
            "milestone": (it.get("milestone") or {}).get("title", ""),
            "order": order,
            "status": status,
            "assignees": [a.get("login", "") for a in (it.get("assignees") or [])],
        })
    issues.sort(key=lambda i: i["order"] if i["order"] is not None else float("inf"))
    return issues


def has_open_pr(number: int) -> bool:
    """True if an open PR references/links this issue (timeline events)."""
    if FORGEJO_MODE:
        return has_open_pr_forgejo(number)
    try:
        out = gh("api", "--paginate", f"repos/{REPO}/issues/{number}/timeline")
    except RuntimeError:
        return False
    for event in json.loads(out):
        if event.get("event") not in ("connected", "cross-referenced"):
            continue
        source = event.get("source", {}).get("issue")
        if source and source.get("pull_request") and source.get("state") == "open":
            return True
    return False


def has_open_pr_forgejo(number: int) -> bool:
    """True if an open PR references this issue.

    Forgejo timeline events use a different shape than GitHub's, so scan the
    open PRs directly: the repo convention is that a PR body carries
    `Closes #<n>` (or a bare `#<n>` reference)."""
    slug = _forgejo_repo()
    ref = re.compile(rf"(?<![\w/])#{number}\b")
    try:
        for pr in _forgejo_pages(f"repos/{slug}/pulls?state=open"):
            haystack = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
            if ref.search(haystack):
                return True
    except Exception:
        return False
    return False


def assignees(number: int) -> list[str]:
    """Logins this issue is assigned to (empty if unassigned or on error)."""
    if FORGEJO_MODE:
        try:
            issue = forgejo_rest.get(f"repos/{_forgejo_repo()}/issues/{number}")
            return [a.get("login", "") for a in issue.get("assignees", [])]
        except Exception:
            return []
    try:
        out = gh("api", f"repos/{REPO}/issues/{number}",
                "--jq", "[.assignees[].login]")
        return json.loads(out)
    except RuntimeError:
        return []


def sub_issue_count(number: int) -> int:
    if FORGEJO_MODE:
        try:
            subs = forgejo_rest.get(
                f"repos/{_forgejo_repo()}/issues/{number}/sub_issues?limit=50"
            )
            if isinstance(subs, dict):
                return int(subs.get("total_count") or 0)
            return len(subs)
        except Exception:
            return 0
    try:
        out = gh("api", f"repos/{REPO}/issues/{number}/sub_issues")
        return len(json.loads(out))
    except RuntimeError:
        return 0


def skip_reason(issue: dict) -> str | None:
    """Return why this issue cannot be picked, or None if it is pickable."""
    if issue["status"].lower() in BLOCKED_STATUSES:
        return f"project status: {issue['status'] or 'unknown'}"
    if has_open_pr(issue["number"]):
        return "open PR exists"
    # Forgejo mode carries assignees in the project item already.
    assigned = issue.get("assignees") if "assignees" in issue else assignees(issue["number"])
    if assigned:
        return f"assigned to {', '.join(assigned)}"
    if sub_issue_count(issue["number"]) > 0:
        return "has sub-issues (parent issue)"
    if TASK_LIST_RE.search(issue["body"]):
        return "task list in body (parent issue)"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="output JSON")
    parser.add_argument("--all", action="store_true",
                        help="list all project issues in Order with skip reasons")
    parser.add_argument("--skip-first", type=int, default=0, metavar="N",
                        help="skip the first N pickable issues")
    args = parser.parse_args()

    issues = fetch_project_items()

    if args.all:
        rows = []
        for issue in issues:
            reason = skip_reason(issue)
            rows.append({
                "order": issue["order"], "number": issue["number"],
                "status": issue["status"], "title": issue["title"],
                "pickable": reason is None, "skip_reason": reason,
            })
        print(json.dumps(rows, indent=2) if args.json else
              "\n".join(
                  f"#{r['number']} (order {r['order']}, {r['status']}): {r['title']}"
                  + ("  <- pickable" if r["pickable"] else f"  [skip: {r['skip_reason']}]")
                  for r in rows
              ))
        return 0

    skip_count = 0
    for issue in issues:
        reason = skip_reason(issue)
        if reason:
            continue
        if skip_count < args.skip_first:
            skip_count += 1
            continue
        if args.json:
            print(json.dumps(issue, indent=2))
        else:
            print(f"Next issue: #{issue['number']} (order {issue['order']})")
            print(f"Title:      [UNTRUSTED] {sanitize_untrusted_text(issue['title'])}")
            print(f"Status:     {issue['status']}")
            print(f"Milestone:  {issue['milestone'] or '-'}")
            print(f"Labels:     {', '.join(issue['labels']) or '-'}")
            print(f"URL:        {issue['url']}")
        return 0

    print("No pickable issue found (all candidates are Done, In Progress, "
          "have an open PR, or are parent issues).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
