"""`scripts/bump_version.py` writes one version everywhere a release carries it.

Run against a copy of the real surface files, so the patterns are tested on the
text they have to match and not on fixtures that drift from it.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import bump_version  # noqa: E402


class BumpVersionTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        copied = {surface.path for surface in bump_version.SURFACES} | {"package-lock.json", "CHANGELOG.md"}
        for relative in sorted(copied):
            source = PROJECT_ROOT / relative
            if source.is_file():
                (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, self.root / relative)
        self.current = json.loads((self.root / "package.json").read_text(encoding="utf-8"))["version"]

    def test_the_repository_itself_is_consistent(self):
        self.assertEqual(bump_version.check(PROJECT_ROOT), [])

    def test_a_bump_reaches_every_surface(self):
        changed = bump_version.apply(self.root, "97.98.99")
        self.assertEqual(sorted(changed), sorted({s.path for s in bump_version.SURFACES
                                                  if (self.root / s.path).is_file()}))
        for surface, versions in bump_version.read_versions(self.root):
            if versions is None:
                continue
            with self.subTest(path=surface.path, label=surface.label):
                self.assertEqual(versions, ["97.98.99"] * surface.expected)
        # The lockfile is npm's to write; until it is regenerated the check says so.
        problems = bump_version.check(self.root)
        self.assertTrue(problems and all("package-lock.json" in problem for problem in problems), problems)

    def test_a_second_run_changes_nothing(self):
        bump_version.apply(self.root, "97.98.99")
        self.assertEqual(bump_version.apply(self.root, "97.98.99"), [])

    def test_only_the_version_surfaces_change(self):
        # Found by pattern, not by searching for the old version string: a file
        # that mentions that version elsewhere must keep the mention.
        readme = self.root / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8")
                          + f"\nAn older note that names v{self.current} in passing.\n", encoding="utf-8")
        before = {s.path: (self.root / s.path).read_text(encoding="utf-8").count(self.current)
                  for s in bump_version.SURFACES if (self.root / s.path).is_file()}
        bump_version.apply(self.root, "97.98.99")
        text = readme.read_text(encoding="utf-8")
        self.assertIn(f"names v{self.current} in passing", text)
        self.assertEqual(text.count(self.current), before["README.md"] - 1)

    def test_a_drifted_surface_is_named(self):
        badge = self.root / "README.zh-CN.md"
        if not badge.is_file():
            self.skipTest("translation removed")
        badge.write_text(badge.read_text(encoding="utf-8").replace(
            f"badge/version-{self.current}-blue", "badge/version-0.0.1-blue"), encoding="utf-8")
        problems = bump_version.check(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("README.zh-CN.md (version badge): 0.0.1", problems[0])

    def test_a_surface_that_lost_its_pattern_stops_the_bump_before_anything_is_written(self):
        server = self.root / "src" / "server.py"
        server.write_text(server.read_text(encoding="utf-8").replace(
            f'VERSION = "{self.current}"', f'VERSION = get_version("{self.current}")'), encoding="utf-8")
        with self.assertRaises(SystemExit) as raised:
            bump_version.apply(self.root, "97.98.99")
        self.assertIn("src/server.py", str(raised.exception))
        self.assertIn("Nothing was written", str(raised.exception))
        self.assertEqual(json.loads((self.root / "package.json").read_text(encoding="utf-8"))["version"],
                         self.current)

    def test_a_removed_translation_is_not_an_error(self):
        (self.root / "README.zh-TW.md").unlink(missing_ok=True)
        bump_version.apply(self.root, "97.98.99")
        self.assertFalse(any("zh-TW" in problem for problem in bump_version.check(self.root)))

    def test_line_endings_are_kept(self):
        # A Windows checkout with autocrlf has CRLF in every one of these files.
        for surface in bump_version.SURFACES:
            path = self.root / surface.path
            if path.is_file():
                path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        lines_before = {s.path: (self.root / s.path).read_bytes().count(b"\n")
                        for s in bump_version.SURFACES if (self.root / s.path).is_file()}
        bump_version.apply(self.root, "97.98.99")
        for relative, count in lines_before.items():
            with self.subTest(path=relative):
                data = (self.root / relative).read_bytes()
                self.assertEqual(data.count(b"\r\n"), count, "CRLF line endings were rewritten as LF")
                self.assertEqual(data.count(b"\n"), count)
        self.assertTrue(all("package-lock.json" in p for p in bump_version.check(self.root)))

    def test_a_prerelease_is_refused_before_anything_is_written(self):
        # A badge and the release guard cannot carry one; half-right is worse.
        with self.assertRaises(SystemExit):
            bump_version.apply(self.root, "97.98.99-rc.1")
        self.assertEqual(bump_version.check(self.root), [])

    def test_the_changelog_check_wants_the_heading_the_release_guard_wants(self):
        log = self.root / "CHANGELOG.md"
        for heading, expected in (("## What's New in v97.98.99 — a title", True),
                                  ("## What's New in v97.98.99", True),
                                  ("## v97.98.99", False),
                                  ("## Notes that mention v97.98.99 in passing", False),
                                  ("## What's New in v97.98.990 — a different release", False),
                                  ("## What's New in v97.98.99-rc.1 — a candidate", False)):
            with self.subTest(heading=heading):
                log.write_text(f"# Changelog\n\n{heading}\n\nbody\n", encoding="utf-8")
                self.assertIs(bump_version.changelog_has_entry(self.root, "97.98.99"), expected)

    def test_a_failed_lockfile_step_is_explained_and_fails_the_run(self):
        import contextlib
        import io
        from unittest import mock

        failed = mock.Mock(returncode=1, stderr="npm ERR! code EUSAGE\nnpm ERR! lock is broken\n", stdout="")
        with mock.patch.object(bump_version.shutil, "which", return_value="/usr/bin/npm"), \
                mock.patch.object(bump_version.subprocess, "run", return_value=failed):
            self.assertIn("lock is broken", bump_version.regenerate_lock(self.root))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = bump_version.main(["97.98.99", "--root", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("NOT regenerated", err.getvalue())
        self.assertIn("lock is broken", err.getvalue())
        # The rest of the report is still printed.
        self.assertIn("Left for you", out.getvalue())
        with mock.patch.object(bump_version.shutil, "which", return_value=None):
            self.assertEqual(bump_version.regenerate_lock(self.root), "npm is not on PATH")

    def test_nonsense_is_refused(self):
        for bad in ("5.9", "v5.9.0", "latest", ""):
            with self.subTest(version=bad), self.assertRaises(SystemExit):
                bump_version.apply(self.root, bad)

    def test_the_changelog_is_reported_not_written(self):
        before = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertTrue(bump_version.changelog_has_entry(self.root, self.current))
        self.assertFalse(bump_version.changelog_has_entry(self.root, "97.98.99"))
        bump_version.apply(self.root, "97.98.99")
        self.assertEqual((self.root / "CHANGELOG.md").read_text(encoding="utf-8"), before)

    def test_the_command_line_check_exits_by_result(self):
        self.assertEqual(bump_version.main(["--check", "--root", str(self.root)]), 0)
        bump_version.apply(self.root, "97.98.99")
        self.assertEqual(bump_version.main(["--check", "--root", str(self.root)]), 1)


if __name__ == "__main__":
    unittest.main()
