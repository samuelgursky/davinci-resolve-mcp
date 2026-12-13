"""The installer's self-update and rollback, against real throwaway git repositories.

A "remote" and a clone of it are created in a temporary directory, so nothing
here reaches a network or this checkout. Only the release lookup is faked.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import install  # noqa: E402
from src.utils import update_check  # noqa: E402


@unittest.skipIf(shutil.which("git") is None, "needs git")
class _Checkout(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp), "USERPROFILE": str(self.tmp),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
            "GIT_TERMINAL_PROMPT": "0",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(name, None)

        self.remote = self.tmp / "remote"
        self.remote.mkdir()
        self.git(self.remote, "init", "-q", "-b", "main")
        (self.remote / ".gitignore").write_text("logs/\n", encoding="utf-8")
        self.shas = {}
        self.release("1.0.0")
        self.clone = self.tmp / "clone"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(self.clone))

        self.latest = {"status": "error"}
        patcher = mock.patch.object(update_check, "check_for_updates", lambda *a, **k: dict(self.latest))
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, where, *args):
        done = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True,
                              encoding="utf-8", check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def commit(self, version):
        server = self.remote / "src" / "server.py"
        server.parent.mkdir(exist_ok=True)
        server.write_text(f'VERSION = "{version}"\n', encoding="utf-8")
        self.git(self.remote, "add", "-A")
        self.git(self.remote, "commit", "-q", "-m", version)
        self.shas[version] = self.git(self.remote, "rev-parse", "HEAD")

    def release(self, version):
        self.commit(version)
        self.git(self.remote, "tag", f"v{version}")

    def head(self):
        return self.git(self.clone, "rev-parse", "HEAD")

    def update(self, **kwargs):
        return install.apply_safe_self_update(str(self.clone), **kwargs)

    def rollback(self):
        return install.rollback_to_previous_build(str(self.clone))

    def edit_locally(self):
        mine = self.clone / "src" / "server.py"
        mine.write_text(mine.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
        return mine

    def stashes(self):
        return self.git(self.clone, "stash", "list")


class RollbackPicksTheBuildBeforeThisOne(_Checkout):

    def test_a_run_that_changed_nothing_is_not_a_rollback_target(self):
        self.release("1.1.0")
        self.assertTrue(self.update()["changed"])
        self.assertFalse(self.update()["changed"])
        result = self.rollback()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.head(), self.shas["1.0.0"])
        self.assertTrue(result["changed"])

    def test_a_history_written_by_an_older_version_is_read_the_same_way(self):
        # It recorded the no-op as a success and had no "changed" field.
        self.release("1.1.0")
        self.update()
        sha = self.head()
        install._record_attempt(str(self.clone), kind="update", success=True, from_sha=sha, to_sha=sha)
        self.assertTrue(self.rollback()["success"])
        self.assertEqual(self.head(), self.shas["1.0.0"])

    def test_a_second_rollback_goes_one_further_back(self):
        for version in ("1.1.0", "1.2.0"):
            self.release(version)
            self.update()
        self.rollback()
        self.assertEqual(self.head(), self.shas["1.1.0"])
        self.rollback()
        self.assertEqual(self.head(), self.shas["1.0.0"])
        result = self.rollback()
        self.assertEqual(result["reason"], "no_target")
        self.assertEqual(self.head(), self.shas["1.0.0"])

    def test_a_build_that_was_rolled_back_from_is_not_returned_to(self):
        self.release("1.1.0")
        self.update()
        self.rollback()
        self.update()           # back on the build that failed
        self.release("1.2.0")
        self.update()
        result = self.rollback()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.head(), self.shas["1.0.0"])

    def test_a_target_that_is_not_a_commit_id_never_reaches_git(self):
        self.release("1.1.0")
        self.update()
        here = self.head()
        history = self.clone / "logs" / "update_history.json"
        for bad in ("origin/main", "--merge", "HEAD~1", "0" * 40, here[:10], None):
            with self.subTest(target=bad):
                history.write_text(json.dumps({"entries": [
                    {"kind": "update", "success": True, "from_sha": bad, "to_sha": here}]}), encoding="utf-8")
                result = self.rollback()
                self.assertFalse(result["success"])
                self.assertEqual(result["reason"], "no_target")
                self.assertEqual(self.head(), here)

    def test_commits_made_here_are_not_thrown_away(self):
        self.release("1.1.0")
        self.update()
        self.edit_locally()
        self.git(self.clone, "commit", "-qam", "my work")
        mine = self.head()
        result = self.rollback()
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "local_commits")
        self.assertEqual(self.head(), mine)


class StashedWorkComesBack(_Checkout):

    def test_an_update_that_stops_early_restores_the_changes(self):
        def no_upstream():
            self.git(self.clone, "branch", "--unset-upstream")

        def no_remote():
            self.git(self.clone, "remote", "set-url", "origin", str(self.tmp / "gone"))

        for reason, breakage in (("fetch_failed", no_remote), ("no_upstream", no_upstream)):
            with self.subTest(reason=reason):
                mine = self.edit_locally()
                text = mine.read_text(encoding="utf-8")
                breakage()
                result = self.update(strategy="stash_if_needed")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(mine.read_text(encoding="utf-8"), text)
                self.assertEqual(self.stashes(), "")

    def test_a_dry_run_leaves_the_changes_and_the_history_alone(self):
        mine = self.edit_locally()
        text = mine.read_text(encoding="utf-8")
        result = self.update(strategy="stash_if_needed", dry_run=True)
        self.assertTrue(result["success"], result)
        self.assertEqual(mine.read_text(encoding="utf-8"), text)
        self.assertEqual(self.stashes(), "")
        self.assertFalse((self.clone / "logs").exists())

    def test_the_stash_restored_is_the_one_this_run_made(self):
        mine = self.edit_locally()
        self.git(self.clone, "stash", "push", "-q", "-m", "older, the user's own")
        (self.clone / "new.txt").write_text("this run", encoding="utf-8")
        self.release("1.1.0")
        real = install._run_git

        def another_stash_lands_on_top(project, args, **kwargs):
            done = real(project, args, **kwargs)
            if args[0] == "fetch":
                (self.clone / "other.txt").write_text("somebody else", encoding="utf-8")
                self.git(self.clone, "stash", "push", "-q", "-u", "-m", "concurrent")
            return done

        with mock.patch.object(install, "_run_git", another_stash_lands_on_top):
            result = self.update(strategy="stash_if_needed")
        self.assertTrue(result["success"], result)
        self.assertEqual((self.clone / "new.txt").read_text(encoding="utf-8"), "this run")
        self.assertFalse((self.clone / "other.txt").exists())
        self.assertIn("concurrent", self.stashes())
        self.assertIn("older, the user's own", self.stashes())
        self.assertNotIn("# mine", mine.read_text(encoding="utf-8"))

    def test_changes_that_no_longer_fit_stay_in_the_stash_and_are_reported(self):
        self.edit_locally()
        self.release("1.1.0")
        result = self.update(strategy="stash_if_needed")
        self.assertTrue(result["success"])
        self.assertTrue(result["stash_pop_conflict"])
        self.assertIn("mcp-update-autostash", self.stashes())


class UpdateInstallsTheReleaseItOffered(_Checkout):

    def test_commits_after_the_release_are_not_installed(self):
        self.release("1.1.0")
        self.commit("1.2.0-unreleased")
        self.latest = {"status": "update_available", "latest_tag": "v1.1.0", "latest_version": "1.1.0"}
        result = self.update()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.head(), self.shas["1.1.0"])
        self.assertEqual(result["to_version"], "1.1.0")
        self.assertIs(result["integrity"]["verified"], True)
        self.assertEqual(result["integrity"]["expected_sha"], self.shas["1.1.0"])

    def test_without_a_usable_release_tag_it_follows_the_branch(self):
        self.release("1.1.0")
        for tag in (None, "v9.9.9", "--help"):
            with self.subTest(tag=tag):
                self.latest = {"status": "update_available", "latest_tag": tag}
                result = self.update()
                self.assertTrue(result["success"], result)
                self.assertEqual(self.head(), self.shas["1.1.0"])
                self.assertIsNone(result["integrity"]["verified"])

    def test_a_branch_the_release_is_not_on_is_followed_as_before(self):
        self.git(self.remote, "checkout", "-q", "-b", "side", self.shas["1.0.0"])
        self.git(self.clone, "fetch", "-q")
        self.git(self.clone, "checkout", "-q", "side")
        self.git(self.remote, "checkout", "-q", "main")
        self.release("1.1.0")
        self.latest = {"status": "update_available", "latest_tag": "v1.1.0"}
        result = self.update()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.head(), self.shas["1.0.0"])


if __name__ == "__main__":
    unittest.main()
