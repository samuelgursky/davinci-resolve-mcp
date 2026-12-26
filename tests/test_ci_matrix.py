"""The CI workflow keeps the platform and version cells it was given.

A matrix entry is one line, and dropping it turns nothing red: the job that
would have failed simply no longer exists. These are the cells added after
breakage reached users from a platform or version CI did not run, so each is
named here with the reason, and removing one has to be done on purpose.

Read as text: the suite does not depend on a YAML parser.
"""

import re
import unittest
from pathlib import Path

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


class CiMatrixTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.text = CI.read_text(encoding="utf-8")

    def test_the_python_matrix_covers_the_floor_and_a_current_line(self):
        match = re.search(r'python-version: \[([^\]]+)\]', self.text)
        self.assertIsNotNone(match, "ci.yml has no Python version matrix")
        versions = re.findall(r'"([0-9.]+)"', match.group(1))
        # 3.10 is the declared floor (issue #314 only showed there); 3.13 is the
        # newest line the docs promise and the launcher flags as an ABI risk.
        for needed in ("3.10", "3.11", "3.13"):
            self.assertIn(needed, versions)

    def test_the_python_suite_runs_on_all_three_platforms(self):
        for runner, why in (("ubuntu-latest", "the reference platform"),
                            ("windows-latest", "CRLF and path bugs (#278, #387)"),
                            ("macos-latest", "where the server is developed and most users run Resolve")):
            with self.subTest(runner=runner):
                jobs = re.findall(r"(?m)^  ([\w-]+):\n(?:    .*\n|\s*\n)*?    runs-on: " + re.escape(runner), self.text)
                self.assertTrue(any(job.startswith("test") for job in jobs),
                                f"no Python test job runs on {runner} ({why})")

    def test_the_node_suite_runs_on_all_three_platforms(self):
        head = self.text.split("  advanced-node:", 1)[1].split("    steps:", 1)[0]
        # The `os:` lines themselves: the runner names also appear in the
        # `continue-on-error` expression, which would satisfy a plain search.
        cells = re.findall(r"(?m)^\s+(?:- )?os: \[?([\w-]+)\]?\s*$", head)
        for runner in ("ubuntu-latest", "windows-latest", "macos-latest"):
            with self.subTest(runner=runner):
                self.assertIn(runner, cells, f"the advanced suite's matrix has no {runner} cell")

    def test_no_cell_is_forgiven(self):
        # `continue-on-error` is how a new cell reports without blocking a
        # publish. It also shows a green tick on a failing job, so one left on
        # a cell that passes hides the day it stops passing. Every cell has now
        # been seen to pass and is required. To add a new non-blocking cell,
        # list it here with what it reports, so that it is a decision and has
        # an owner, and take it off again once it passes.
        forgiven = re.findall(r"(?m)^ +continue-on-error: (.+)$", self.text)
        self.assertEqual(forgiven, [])

    def test_no_job_can_hold_a_publish_open_indefinitely(self):
        # A publish waits for every job here, forgiven or not.
        jobs = re.findall(r"(?m)^  ([\w-]+):\n((?:    .*\n|\s*\n)+?)    steps:", self.text.split("\njobs:\n", 1)[1])
        self.assertGreaterEqual(len(jobs), 4)
        for name, head in jobs:
            with self.subTest(job=name):
                self.assertRegex(head, r"(?m)^    timeout-minutes: \d+", f"job {name} has no timeout")

    def test_the_node_matrix_keeps_the_floor_and_both_sqlite_backends(self):
        block = self.text.split("  advanced-node:", 1)[1].split("    steps:", 1)[0]
        match = re.search(r"(?m)^\s+node-version: \[([^\]]+)\]", block)
        self.assertIsNotNone(match, "the advanced suite has no Node version matrix")
        versions = re.findall(r'"([0-9.]+)"', match.group(1))
        for needed, why in (("20", "the engines floor; code needing 22 passed CI without it (#312)"),
                            ("22", "the current LTS line"),
                            ("24", "opens databases with node:sqlite, not better-sqlite3 (#482)")):
            self.assertIn(needed, versions, f"Node {needed}: {why}")

    def test_the_install_from_tarball_check_runs_on_all_three_platforms(self):
        self.assertGreaterEqual(self.text.count("python scripts/packed_install_smoke.py"), 3)


if __name__ == "__main__":
    unittest.main()
