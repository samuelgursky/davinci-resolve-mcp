"""The publish workflow must wait for the full CI workflow on the ref it publishes.

Until v5.8.1 a `v*` tag ran an import test and a few static guards and then
published, whatever state the branch was in. The full suite, the Node suite and
the Windows job ran on the branch push only, and nothing connected the two. The
gate is two pieces of YAML that are easy to remove one at a time without the
other noticing, so both halves are asserted here.

The workflows are read as text: the suite does not depend on a YAML parser.
"""

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _steps(block):
    """The text of each step of a job."""
    return re.split(r"(?m)^      - ", block.split("    steps:\n", 1)[1])[1:]


def _script(step):
    """The shell text of a step's `run: |`."""
    return textwrap.dedent(step.split("run: |\n", 1)[1])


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
        self.assertRegex(block, r"(?m)^    needs:\s*\[[^\]]*\bbuild\b[^\]]*\]\s*$",
                         "the publish job does not need the job that tested the package")

    def test_ci_and_publish_use_one_resolved_commit(self):
        # A dispatch can name a branch. If the two jobs each resolved it, a push
        # in between would have CI test one commit and publish ship another; and
        # without any ref CI would test the dispatching branch, not the tag.
        resolve = _job_block(self.publish, "commit")
        self.assertIsNotNone(resolve, "npm-publish.yml has no `commit` job")
        self.assertIn("git rev-parse HEAD", resolve)
        self.assertIn(f"ref: {self.SHA}", _job_block(self.publish, "ci"),
                      "the ci job is not told which commit to test")
        self.assertIn(f"ref: {self.SHA}", _job_block(self.publish, "build"),
                      "the package is not built from the commit CI tested")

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
        checkouts = re.findall(r"uses: actions/checkout@\S+[^\n]*\n((?:        .*\n)*)", self.ci)
        self.assertGreaterEqual(len(checkouts), 3)
        for following in checkouts:
            self.assertIn("ref: ${{ inputs.ref || '' }}", following)

    def test_the_publish_job_still_lives_in_the_publish_workflow(self):
        # npm trusted publishing validates the workflow file of the job that
        # publishes. Moving `npm publish` into the reusable workflow breaks it.
        self.assertRegex(_job_block(self.publish, "publish"), r"(?m)^\s+run: npm publish\b")
        self.assertNotRegex(self.ci, r"(?m)^\s+run:.*\bnpm publish\b")

    # ── who holds the publishing identity ──

    def test_only_the_publish_job_can_ask_for_the_publishing_identity(self):
        holders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            top, jobs = text.split("\njobs:\n", 1)
            self.assertNotIn("id-token", re.sub(r"#.*", "", top),
                             f"{path.name} gives every job the publishing identity")
            for name in re.findall(r"(?m)^  ([\w-]+):$", jobs):
                if "id-token: write" in re.sub(r"#.*", "", _job_block(text, name) or ""):
                    holders.append((path.name, name))
        self.assertEqual(holders, [("npm-publish.yml", "publish")])

    def test_the_publish_job_runs_nothing_from_the_package_or_its_dependencies(self):
        # Whatever runs in this job can publish. So it gets the finished
        # tarball and uploads it: no checkout, no install, no build, no tests.
        block = re.sub(r"(?m)#.*$", "", _job_block(self.publish, "publish"))
        self.assertNotIn("actions/checkout", block)
        for command in (r"pip3? ", r"python3? ", r"npm (install|ci|run|exec|pack|test)\b", r"npx ", r"node (?!-)",
                        r"(curl|wget) ", r"(ba)?sh \S+\.sh"):
            with self.subTest(command=command):
                self.assertNotRegex(block, rf"(?m)(^|[\s;|&(]){command}")
        self.assertEqual(sorted(re.findall(r"uses: ([\w./-]+)@", block)),
                         ["actions/download-artifact", "actions/setup-node"])

    def test_what_is_published_is_the_tarball_that_was_tested(self):
        build = _job_block(self.publish, "build")
        self.assertIn('packed_install_smoke.py --tarball "${TARBALL}"', build)
        self.assertLess(build.index("packed_install_smoke.py"), build.index("actions/upload-artifact"))
        publish = _job_block(self.publish, "publish")
        self.assertRegex(publish, r'(?m)^\s+run: npm publish "\./\$\{TARBALL\}".* --provenance\b')
        self.assertLess(publish.index("sha256sum --check"), publish.index("run: npm publish"))

    def test_every_action_is_pinned_to_a_commit(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for action, ref in re.findall(r"uses: ([\w-]+/[\w./-]+)@(\S+)", path.read_text(encoding="utf-8")):
                with self.subTest(workflow=path.name, action=action):
                    self.assertRegex(ref, r"^[0-9a-f]{40}$", "a tag can be moved to other code")

    def test_ci_checks_whitespace_in_what_changed(self):
        # With no commits named, `git diff` compares the clean checkout with itself.
        self.assertRegex(self.ci, r"(?m)^\s+run: git diff --check HEAD\^1 HEAD$")
        test_job = _job_block(self.ci, "test")
        self.assertRegex(test_job, r"(?m)^\s+fetch-depth: 2$")


@unittest.skipIf(os.name == "nt" or not shutil.which("bash") or not shutil.which("node"), "needs bash and node")
class PublishStepsTest(unittest.TestCase):
    """The shell in the publish job, run against a stand-in for npm."""

    def run_step(self, name_start, registry, **env):
        publish = (WORKFLOWS / "npm-publish.yml").read_text(encoding="utf-8")
        step = next(s for s in _steps(_job_block(publish, "publish")) if s.startswith(f"name: {name_start}"))
        with tempfile.TemporaryDirectory() as tmp:
            npm = Path(tmp) / "npm"
            cases = "".join(f"  '{query}') printf '%s' '{answer}';;\n" for query, answer in registry.items())
            npm.write_text('#!/bin/sh\necho "$*" >> "$NPM_LOG"\ncase "$*" in\n' + cases
                           + "  view*) exit 1;;\nesac\n", encoding="utf-8")
            npm.chmod(0o755)
            output, log = Path(tmp) / "output", Path(tmp) / "log"
            output.touch()
            log.touch()
            done = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", _script(step)], capture_output=True, text=True,
                encoding="utf-8", check=False, timeout=60,
                env={"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "GITHUB_OUTPUT": str(output),
                     "NPM_LOG": str(log), "PACKAGE_NAME": "pkg", "PACKAGE_VERSION": "1.2.0",
                     "SHASUM": "aaa", **env})
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            return done.stdout, output.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")

    def test_a_new_version_is_published(self):
        _, output, _ = self.run_step("Check npm version availability", {})
        self.assertIn("publish=true", output)

    def test_a_published_version_is_skipped_and_compared(self):
        for shasum, warns in (("aaa", False), ("bbb", True)):
            with self.subTest(shasum=shasum):
                out, output, _ = self.run_step("Check npm version availability",
                                               {"view pkg@1.2.0 dist.shasum": shasum})
                self.assertIn("publish=false", output)
                self.assertEqual("::warning::" in out, warns)

    def test_latest_is_moved_forward_and_never_back(self):
        cases = (
            # published versions as the registry lists them, latest, expected move
            ('["1.1.0","1.2.0","1.3.0"]', "1.2.0", "1.3.0"),
            ('["1.1.0"]', "1.2.0", None),           # nothing to do
            ('["1.1.0","1.2.0"]', "1.10.0", None),  # the list lags a newer release
            ('["1.1.0","2.0.0-beta.1"]', "1.1.0", "1.2.0"),
        )
        for versions, latest, moved in cases:
            with self.subTest(versions=versions, latest=latest):
                _, _, log = self.run_step("Keep the latest dist-tag", {
                    "view pkg versions --json": versions, "view pkg dist-tags.latest": latest})
                moves = re.findall(r"dist-tag add pkg@(\S+) latest", log)
                self.assertEqual(moves, [moved] if moved else [])


if __name__ == "__main__":
    unittest.main()
