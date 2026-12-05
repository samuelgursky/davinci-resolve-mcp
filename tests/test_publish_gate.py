"""The publish workflow must wait for the full CI workflow on the ref it publishes.

Until v5.8.1 a `v*` tag ran an import test and a few static guards and then
published, whatever state the branch was in. The full suite, the Node suite and
the Windows job ran on the branch push only, and nothing connected the two. The
gate is two pieces of YAML that are easy to remove one at a time without the
other noticing, so both halves are asserted here.

The workflows are read as text: the suite does not depend on a YAML parser.
"""

import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _job_block(text, name):
    """The lines of one top-level job, up to the next job or the end of file."""
    match = re.search(rf"^  {re.escape(name)}:\n((?:(?:    .*|\s*)\n)+)", text, re.M)
    return match.group(1) if match else None


class PublishGateTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        cls.publish = (WORKFLOWS / "npm-publish.yml").read_text(encoding="utf-8")

    def test_ci_can_be_called_by_another_workflow(self):
        self.assertRegex(self.ci, r"(?m)^  workflow_call:",
                         "ci.yml is no longer callable, so the publish workflow cannot require it")

    SHA = "${{ needs.commit.outputs.sha }}"

    def test_publish_runs_the_ci_workflow(self):
        block = _job_block(self.publish, "ci")
        self.assertIsNotNone(block, "npm-publish.yml has no `ci` job")
        self.assertRegex(block, r"uses:\s*\./\.github/workflows/ci\.yml")

    def test_the_ci_job_cannot_be_switched_off(self):
        block = _job_block(self.publish, "ci")
        self.assertNotRegex(block, r"(?m)^    if:", "a condition on the ci job can skip the gate")

    def test_publish_waits_for_ci(self):
        block = _job_block(self.publish, "publish")
        self.assertIsNotNone(block, "npm-publish.yml has no `publish` job")
        self.assertRegex(block, r"(?m)^    needs:\s*(ci|\[[^\]]*\bci\b[^\]]*\])\s*$",
                         "the publish job does not need the ci job, so a red suite still publishes")

    def test_ci_and_publish_use_one_resolved_commit(self):
        # A dispatch can name a branch. If the two jobs each resolved it, a push
        # in between would have CI test one commit and publish ship another; and
        # without any ref CI would test the dispatching branch, not the tag.
        resolve = _job_block(self.publish, "commit")
        self.assertIsNotNone(resolve, "npm-publish.yml has no `commit` job")
        self.assertIn("git rev-parse HEAD", resolve)
        self.assertIn(f"ref: {self.SHA}", _job_block(self.publish, "ci"),
                      "the ci job is not told which commit to test")
        self.assertIn(f"ref: {self.SHA}", _job_block(self.publish, "publish"),
                      "the publish job does not check out the commit CI tested")

    def test_the_publish_job_is_not_allowed_to_skip_a_failed_ci(self):
        # `if: always()` (or `!cancelled()`) on a job makes it run even when a
        # job it needs failed, which would turn the gate into a formality.
        # Any job-level condition, not only the status functions: an `if:` is
        # how a job runs after a failed dependency.
        block = _job_block(self.publish, "publish")
        head = block.split("    steps:", 1)[0]
        self.assertNotRegex(head, r"(?m)^    if:")

    def test_every_ci_job_checks_out_the_ref_it_was_asked_to_test(self):
        # A dispatched publish names its ref. A job that checks out the default
        # ref instead would test one commit and publish another.
        checkouts = re.findall(r"uses: actions/checkout@\S+\n((?:        .*\n)*)", self.ci)
        self.assertGreaterEqual(len(checkouts), 3)
        for following in checkouts:
            self.assertIn("ref: ${{ inputs.ref || '' }}", following)

    def test_the_publish_job_still_lives_in_the_publish_workflow(self):
        # npm trusted publishing validates the workflow file of the job that
        # publishes. Moving `npm publish` into the reusable workflow breaks it.
        self.assertRegex(_job_block(self.publish, "publish"), r"(?m)^\s+run: npm publish\b")
        self.assertNotRegex(self.ci, r"(?m)^\s+run:.*\bnpm publish\b")


if __name__ == "__main__":
    unittest.main()
