"""Tests for the dual-backend tools/next_issue.py (Forgejo mode + gh parity)."""

import importlib.util
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "tools" / "next_issue.py"

_counter = [0]


def load_next_issue(forgejo: bool):
    """Load tools/next_issue.py fresh, with or without FORGEJO_API_URL set."""
    _counter[0] += 1
    name = f"next_issue_test_{_counter[0]}"
    spec = importlib.util.spec_from_file_location(name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    old = os.environ.get("FORGEJO_API_URL")
    if forgejo:
        os.environ["FORGEJO_API_URL"] = "https://codeberg.org/api/v1"
    else:
        os.environ.pop("FORGEJO_API_URL", None)
    try:
        spec.loader.exec_module(module)
    finally:
        if old is None:
            os.environ.pop("FORGEJO_API_URL", None)
        else:
            os.environ["FORGEJO_API_URL"] = old
    return module


def issue_payload(number, labels=(), body="", assignees=(), milestone=None, title="t"):
    return {
        "number": number,
        "title": title or f"issue {number}",
        "html_url": f"https://codeberg.org/x/y/issues/{number}",
        "body": body,
        "labels": [{"name": n} for n in labels],
        "milestone": {"title": milestone} if milestone else None,
        "assignees": [{"login": a} for a in assignees],
    }


class ForgejoFetchTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_next_issue(forgejo=True)
        self.assertTrue(self.mod.FORGEJO_MODE)

    def test_parses_labels_order_status_and_sorts(self):
        pages = {
            1: [
                issue_payload(5, labels=["roadmap-project", "order:1201", "status:Todo"]),
                issue_payload(3, labels=["roadmap-project", "status:In Progress", "order:5"]),
                issue_payload(9, labels=["roadmap-project"]),  # no order label
            ],
        }

        def fake_get(path):
            if "issues?state=all" in path:
                m = __import__("re").search(r"page=(\d+)", path)
                return pages.get(int(m.group(1)), [])
            raise AssertionError(path)

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            items = self.mod.fetch_project_items()
        self.assertEqual([i["number"] for i in items], [3, 5, 9])
        self.assertEqual(items[0]["order"], 5)
        self.assertEqual(items[0]["status"], "In Progress")
        self.assertEqual(items[1]["order"], 1201)
        self.assertIsNone(items[2]["order"])
        self.assertEqual(items[1]["labels"], ["roadmap-project", "order:1201", "status:Todo"])

    def test_pagination(self):
        first = [issue_payload(n, labels=["roadmap-project", f"order:{n}"]) for n in range(50)]
        second = [issue_payload(100, labels=["roadmap-project", "order:999"])]

        def fake_get(path):
            if "page=1" in path:
                return first
            if "page=2" in path:
                return second
            return []

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            items = self.mod.fetch_project_items()
        self.assertEqual(len(items), 51)
        self.assertEqual(items[-1]["number"], 100)  # order 999 sorts last

    def test_null_assignees_parse_as_empty(self):
        # Forgejo returns "assignees": null (not []) for unassigned issues.
        payload = issue_payload(7, labels=["roadmap-project", "order:1"])
        payload["assignees"] = None

        def fake_get(path):
            if "issues?state=all" in path:
                return [payload]
            return []

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            items = self.mod.fetch_project_items()
        self.assertEqual(items[0]["assignees"], [])

    def test_assignees_carried_in_item(self):
        def fake_get(path):
            if "issues?state=all" in path:
                return [issue_payload(7, labels=["roadmap-project", "order:1"],
                                      assignees=["RonaldHensbergen"])]
            return []

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            items = self.mod.fetch_project_items()
        self.assertEqual(items[0]["assignees"], ["RonaldHensbergen"])
        # skip_reason must use the carried assignees without extra API calls
        with mock.patch.object(self.mod, "has_open_pr", return_value=False):
            reason = self.mod.skip_reason(items[0])
        self.assertEqual(reason, "assigned to RonaldHensbergen")


class ForgejoSkipRulesTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_next_issue(forgejo=True)

    def _issue(self, **kw):
        base = {"number": 1, "title": "x", "url": "u", "body": "", "labels": [],
                "milestone": "", "order": 1, "status": "Todo", "assignees": []}
        base.update(kw)
        return base

    def test_blocked_statuses(self):
        for status in ("Done", "In Progress", "done"):
            self.assertIsNotNone(self.mod.skip_reason(self._issue(status=status)))

    def test_open_pr_via_open_pr_body_scan(self):
        def fake_get(path):
            if "pulls?state=open" in path:
                return [{"title": "fix thing", "body": "Closes #42 and see #43"}]
            return []

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            self.assertTrue(self.mod.has_open_pr(42))
            self.assertTrue(self.mod.has_open_pr(43))
            self.assertFalse(self.mod.has_open_pr(7))
            # must not match inside a larger number or a path-like token
            def fake_get2(path):
                return [{"title": "x", "body": "see #421 and /pulls/42"}] if "pulls" in path else []
            with mock.patch.object(self.mod.forgejo_rest, "get", fake_get2):
                self.assertFalse(self.mod.has_open_pr(42))
        with mock.patch.object(self.mod, "has_open_pr", return_value=True):
            self.assertEqual(self.mod.skip_reason(self._issue()), "open PR exists")

    def test_open_pr_scan_error_fails_closed(self):
        def fake_get(path):
            raise RuntimeError("api down")

        with mock.patch.object(self.mod.forgejo_rest, "get", fake_get):
            self.assertFalse(self.mod.has_open_pr(42))

    def test_sub_issues_and_task_list(self):
        with mock.patch.object(self.mod, "has_open_pr", return_value=False):
            with mock.patch.object(self.mod, "sub_issue_count", return_value=2):
                self.assertEqual(self.mod.skip_reason(self._issue()), "has sub-issues (parent issue)")
            with mock.patch.object(self.mod, "sub_issue_count", return_value=0):
                reason = self.mod.skip_reason(self._issue(body="- [ ] step one"))
                self.assertEqual(reason, "task list in body (parent issue)")
                self.assertIsNone(self.mod.skip_reason(self._issue()))

    def test_sub_issue_count_dict_and_list(self):
        with mock.patch.object(self.mod.forgejo_rest, "get",
                               lambda path: {"total_count": 3}):
            self.assertEqual(self.mod.sub_issue_count(1), 3)
        with mock.patch.object(self.mod.forgejo_rest, "get",
                               lambda path: [{"number": 2}, {"number": 3}]):
            self.assertEqual(self.mod.sub_issue_count(1), 2)


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_next_issue(forgejo=True)

    def _run_main(self, argv):
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["next_issue.py", *argv]):
            with redirect_stdout(buf):
                rc = self.mod.main()
        return rc, buf.getvalue()

    def test_picks_lowest_order_pickable(self):
        items = [
            {"number": 1, "title": "done one", "url": "u", "body": "", "labels": [],
             "milestone": "", "order": 1, "status": "Done", "assignees": []},
            {"number": 2, "title": "pick me", "url": "u2", "body": "", "labels": ["bug"],
             "milestone": "", "order": 1201, "status": "Todo", "assignees": []},
            {"number": 3, "title": "later", "url": "u3", "body": "", "labels": [],
             "milestone": "", "order": 1202, "status": "Todo", "assignees": []},
        ]
        with mock.patch.object(self.mod, "fetch_project_items", return_value=items), \
             mock.patch.object(self.mod, "has_open_pr", return_value=False), \
             mock.patch.object(self.mod, "sub_issue_count", return_value=0):
            rc, out = self._run_main(["--json"])
        self.assertEqual(rc, 0)
        picked = json.loads(out)
        self.assertEqual(picked["number"], 2)

    def test_skip_first(self):
        items = [
            {"number": n, "title": f"i{n}", "url": "u", "body": "", "labels": [],
             "milestone": "", "order": 1200 + n, "status": "Todo", "assignees": []}
            for n in (1, 2, 3)
        ]
        with mock.patch.object(self.mod, "fetch_project_items", return_value=items), \
             mock.patch.object(self.mod, "has_open_pr", return_value=False), \
             mock.patch.object(self.mod, "sub_issue_count", return_value=0):
            rc, out = self._run_main(["--skip-first", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("#2", out)

    def test_none_pickable_returns_1(self):
        items = [{"number": 1, "title": "x", "url": "u", "body": "", "labels": [],
                  "milestone": "", "order": 1, "status": "Done", "assignees": []}]
        with mock.patch.object(self.mod, "fetch_project_items", return_value=items):
            rc, _ = self._run_main([])
        self.assertEqual(rc, 1)


class GitHubModeParityTest(unittest.TestCase):
    def test_gh_path_unchanged(self):
        mod = load_next_issue(forgejo=False)
        self.assertFalse(mod.FORGEJO_MODE)
        project_json = json.dumps({"items": [
            {"content": {"type": "Issue", "number": 11, "title": "gh issue",
                         "url": "https://github.com/x/y/issues/11", "body": "b"},
             "labels": ["bug"], "milestone": {"title": "M"}, "order": 7, "status": "Todo"},
            {"content": {"type": "PullRequest", "number": 12}, "order": 1},
        ]})
        completed = mock.Mock(returncode=0, stdout=project_json)
        with mock.patch.object(mod.subprocess, "run", return_value=completed) as run:
            items = mod.fetch_project_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["number"], 11)
        self.assertEqual(items[0]["order"], 7)
        self.assertNotIn("assignees", items[0])  # gh mode still queries per issue
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
