"""What the npm launcher may replace, delete and write, and where it runs.

The launcher keeps a managed copy of the package and replaces it on upgrade.
These tests hold it to its own folder: it replaces only an install it can
recognise, deletes a link rather than what the link points to, writes nothing
on a dry run, and resolves the paths a user types against the user's folder.

Every run gets a temporary HOME and install root.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_managed_install_sync import BOOTSTRAP, NODE, _make_package, requires_node  # noqa: E402

MARKER = ".davinci-resolve-mcp-managed.json"
SYNC_ITEMS = re.findall(
    r'^  "([^"]+)",$',
    re.search(r"const SYNC_ITEMS = \[\n(.*?)\n\];", BOOTSTRAP.read_text(encoding="utf-8"), re.S).group(1),
    re.M)

requires_links = unittest.skipIf(os.name == "nt", "needs symbolic links")

_REPORT = ("import json, os, sys\n"
           "print('REPORT ' + json.dumps({'file': __file__, 'cwd': os.getcwd(), 'argv': sys.argv[1:],\n"
           "                              'path0': sys.path[0]}))\n")


@requires_node
class _Launcher(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "managed"
        self.home = self.tmp / "home"
        self.user = self.tmp / "where the user is"
        self.home.mkdir()
        self.user.mkdir()

    def run_launcher(self, package, *args, env=None, root=None, timeout=120):
        full = dict(os.environ)
        full.update({"HOME": str(self.home), "USERPROFILE": str(self.home),
                     "DAVINCI_RESOLVE_MCP_INSTALL_ROOT": str(root or self.root),
                     "DAVINCI_RESOLVE_MCP_PYTHON": sys.executable})
        full.update(env or {})
        return subprocess.run([NODE, str(package / "bin" / BOOTSTRAP.name), *args],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=full, cwd=str(self.user), timeout=timeout, check=False)

    def package(self, version="1.0.0"):
        """A package holding a stand-in for every item the launcher syncs."""
        package = _make_package(self.tmp, version)
        for item in SYNC_ITEMS:
            target = package / item
            if target.exists():
                continue
            if target.suffix or item == "LICENSE":
                target.write_text(f"{item} {version}\n", encoding="utf-8")
            else:
                target.mkdir(parents=True)
                (target / "ours.txt").write_text(version, encoding="utf-8")
        (package / "install.py").write_text(_REPORT, encoding="utf-8")
        (package / "src" / "__init__.py").write_text("", encoding="utf-8")
        for module in ("cli", "batch_cli", "control_panel"):
            (package / "src" / f"{module}.py").write_text(_REPORT, encoding="utf-8")
        return package

    def report(self, proc):
        for line in proc.stdout.splitlines():
            if line.startswith("REPORT "):
                return json.loads(line[len("REPORT "):])
        self.fail(f"nothing ran: {proc.stdout}\n{proc.stderr}")

    def snapshot(self, root):
        return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


class OnlyOurOwnInstallIsReplaced(_Launcher):

    def test_two_common_file_names_do_not_make_a_folder_ours(self):
        (self.root / "src").mkdir(parents=True)
        (self.root / "docs").mkdir()
        (self.root / "install.py").write_text("# somebody's project\n", encoding="utf-8")
        (self.root / "src" / "server.py").write_text("# somebody's server\n", encoding="utf-8")
        (self.root / "docs" / "thesis.md").write_text("years of work", encoding="utf-8")
        before = self.snapshot(self.root)
        for args in (("sync", "--no-deps"), ("sync", "--no-deps", "--force"), ("doctor",), ("setup", "--dry-run")):
            with self.subTest(args=args):
                proc = self.run_launcher(self.package() if not (self.tmp / "package-1.0.0").exists()
                                         else self.tmp / "package-1.0.0", *args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("non-managed", proc.stderr)
                self.assertEqual(self.snapshot(self.root), before)

    def test_somebody_elses_package_json_does_not_make_it_ours_either(self):
        (self.root / "src").mkdir(parents=True)
        (self.root / "install.py").write_text("", encoding="utf-8")
        (self.root / "src" / "server.py").write_text("", encoding="utf-8")
        for number, text in enumerate(('{"name": "my-server"}', "not json", "null")):
            with self.subTest(package_json=text):
                (self.root / "package.json").write_text(text, encoding="utf-8")
                proc = self.run_launcher(_make_package(self.tmp / f"case-{number}", "1.0.0"), "sync", "--no-deps")
                self.assertIn("non-managed", proc.stderr)

    def test_a_copy_of_this_package_without_a_marker_is_still_upgraded(self):
        shutil.copytree(self.package("1.0.0"), self.root)
        (self.root / "notes.txt").write_text("mine", encoding="utf-8")
        proc = self.run_launcher(self.package("1.1.0"), "sync", "--no-deps")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads((self.root / MARKER).read_text(encoding="utf-8"))["version"], "1.1.0")
        self.assertEqual((self.root / "notes.txt").read_text(encoding="utf-8"), "mine")

    def test_a_git_clone_of_this_repository_is_not_replaced(self):
        shutil.copytree(self.package("1.0.0"), self.root)
        (self.root / ".git").mkdir()
        (self.root / "src" / "server.py").write_text("# uncommitted work\n", encoding="utf-8")
        before = self.snapshot(self.root)
        proc = self.run_launcher(self.package("1.1.0"), "sync", "--no-deps")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("git clone", proc.stderr)
        self.assertEqual(self.snapshot(self.root), before)


@requires_links
class LinksAreNeverFollowedWhenReplacing(_Launcher):

    def _linked_root(self, package):
        """A managed root in which every synced item, and the folder above a nested one, is a link."""
        self.run_launcher(package, "sync", "--no-deps")
        outside = self.tmp / "outside"
        tops = sorted({item.split("/")[0] for item in SYNC_ITEMS})
        for top in tops:
            here, there = self.root / top, outside / top
            was_file = here.is_file()
            there.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(here), str(there))
            if not was_file:
                (there / "precious.txt").write_text("not the launcher's", encoding="utf-8")
                (there / "node_modules").mkdir()
                (there / "node_modules" / "dep.txt").write_text("not the launcher's", encoding="utf-8")
            here.symlink_to(there)
        return outside, tops

    def test_replacing_a_linked_item_leaves_what_it_points_to(self):
        for mode in ({}, {"DAVINCI_RESOLVE_MCP_SYNC_COPY_ONLY": "1"}):
            with self.subTest(mode=mode):
                shutil.rmtree(self.tmp / "outside", ignore_errors=True)
                shutil.rmtree(self.root, ignore_errors=True)
                for version in ("1.0.0", "1.1.0"):
                    shutil.rmtree(self.tmp / f"package-{version}", ignore_errors=True)
                outside, tops = self._linked_root(self.package("1.0.0"))
                before = self.snapshot(outside)
                proc = self.run_launcher(self.package("1.1.0"), "sync", "--no-deps", env=mode)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.snapshot(outside), before)
                for top in tops:
                    self.assertFalse((self.root / top).is_symlink(), f"{top} still leads outside")
                self.assertIs(json.loads((self.root / MARKER).read_text(encoding="utf-8"))["complete"], True)
                for item in SYNC_ITEMS:
                    self.assertTrue((self.root / item).exists(), item)

    def test_a_marker_that_is_a_link_is_replaced_not_written_through(self):
        package = self.package("1.0.0")
        self.run_launcher(package, "sync", "--no-deps")
        victim = self.tmp / "victim.json"
        shutil.move(str(self.root / MARKER), str(victim))
        before = victim.read_text(encoding="utf-8")
        (self.root / MARKER).symlink_to(victim)
        self.run_launcher(package, "sync", "--no-deps")
        self.assertEqual(victim.read_text(encoding="utf-8"), before)

    def test_an_install_folder_the_user_moved_and_linked_still_works(self):
        elsewhere = self.tmp / "big disk"
        elsewhere.mkdir()
        self.root.symlink_to(elsewhere)
        for version in ("1.0.0", "1.1.0"):
            proc = self.run_launcher(self.package(version), "sync", "--no-deps")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.root.is_symlink())
        self.assertIn("1.1.0", (elsewhere / "src" / "server.py").read_text(encoding="utf-8"))

    def test_an_install_folder_that_links_to_home_is_refused(self):
        self.root.symlink_to(self.home)
        proc = self.run_launcher(self.package(), "sync", "--no-deps")
        self.assertIn("unsafe install root", proc.stderr)
        self.assertEqual(list(self.home.iterdir()), [])


class ADryRunWritesNothing(_Launcher):

    def test_on_a_machine_with_no_install(self):
        package = self.package()
        before = self.snapshot(self.tmp)
        proc = self.run_launcher(package, "setup", "--dry-run", "--clients", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.snapshot(self.tmp), before)
        report = self.report(proc)
        self.assertEqual(report["argv"], ["--dry-run", "--clients", "cursor"])
        self.assertIn(str(self.root), proc.stdout)

    def test_over_an_older_install_it_previews_the_new_version(self):
        self.run_launcher(self.package("1.0.0"), "sync", "--no-deps")
        newer = self.package("1.1.0")
        before = self.snapshot(self.tmp)
        report = self.report(self.run_launcher(newer, "setup", "--dry-run"))
        self.assertEqual(self.snapshot(self.tmp), before)
        self.assertEqual(Path(report["file"]), newer / "install.py")

    def test_over_the_same_version_it_uses_the_install(self):
        package = self.package()
        self.run_launcher(package, "sync", "--no-deps")
        report = self.report(self.run_launcher(package, "setup", "--dry-run"))
        self.assertEqual(Path(report["file"]), self.root / "install.py")

    def test_a_real_setup_still_installs(self):
        report = self.report(self.run_launcher(self.package(), "setup"))
        self.assertEqual(Path(report["file"]), self.root / "install.py")
        self.assertTrue((self.root / MARKER).is_file())


class CommandsRunWhereTheUserIs(_Launcher):

    def test_relative_paths_mean_the_users_folder(self):
        # A folder named src here must not be taken for the server's own.
        (self.user / "src").mkdir()
        (self.user / "src" / "__init__.py").write_text("raise SystemExit('the wrong src')\n", encoding="utf-8")
        (self.user / "runpy.py").write_text("raise SystemExit('the wrong runpy')\n", encoding="utf-8")
        package = self.package()
        for command, args in (("cli", ["media_pool", "x", "--file", "clips/a.json"]),
                              ("batch", ["run", "./footage", "--json"]), ("setup", [])):
            with self.subTest(command=command):
                report = self.report(self.run_launcher(package, command, *args))
                self.assertEqual(Path(report["cwd"]), self.user)
                self.assertEqual(report["argv"], args)
                self.assertTrue(Path(report["file"]).is_relative_to(self.root), report["file"])


class AWorkInProgressCopyIsNotTheRelease(_Launcher):

    def test_the_release_replaces_a_copy_made_from_a_checkout_of_the_same_version(self):
        checkout = self.package("1.0.0")
        (checkout / ".git").mkdir()
        (checkout / "src" / "server.py").write_text("# half finished\n", encoding="utf-8")
        self.run_launcher(checkout, "sync", "--no-deps")
        self.assertIn("half finished", (self.root / "src" / "server.py").read_text(encoding="utf-8"))
        shutil.rmtree(checkout)
        release = self.package("1.0.0")
        self.run_launcher(release, "sync", "--no-deps", "--if-needed")
        self.assertNotIn("half finished", (self.root / "src" / "server.py").read_text(encoding="utf-8"))
        # ...once. After that it is an ordinary install of that version.
        (self.root / "src" / "SENTINEL").write_text("", encoding="utf-8")
        self.run_launcher(release, "sync", "--no-deps", "--if-needed")
        self.assertTrue((self.root / "src" / "SENTINEL").exists())


class TheSyncLockHolds(_Launcher):
    """The launcher's own functions, with its start-up call replaced by a scenario."""

    def scenario(self, script, **env):
        package = self.package()
        source = BOOTSTRAP.read_text(encoding="utf-8")
        head, found, _ = source.rpartition("\nmain();")
        self.assertTrue(found, "the launcher no longer ends by calling main()")
        (package / "bin" / BOOTSTRAP.name).write_text(head + "\n" + script, encoding="utf-8")
        self.root.mkdir()
        started = time.monotonic()
        proc = self.run_launcher(package, env={"DAVINCI_RESOLVE_MCP_SYNC_LOCK_WAIT_MS": "400", **env})
        return proc, time.monotonic() - started

    _HELD = """
const root = installRoot();
const lockPath = path.join(root, SYNC_LOCK);
const hold = (startedAt) => fs.writeFileSync(
  lockPath, JSON.stringify({ pid: process.pid, startedAt, token: "the-holder" }));
hold(Date.now() - 10 * SYNC_LOCK_STALE_MS);
"""

    def test_a_holder_that_reports_in_while_being_judged_keeps_its_lock(self):
        # It looked abandoned when read, and renewed the lock before removal.
        proc, _ = self.scenario(self._HELD + """
const judge = pidAlive;
pidAlive = (pid) => { hold(Date.now()); return judge(pid); };
try { acquireSyncLock(root); console.log("TAKEN"); } catch (error) { console.log(error.message); }
console.log(readLock(lockPath).token);
""")
        self.assertIn("still updating", proc.stdout, proc.stderr)
        self.assertTrue(proc.stdout.rstrip().endswith("the-holder"), proc.stdout)

    def test_waiting_ends_at_the_deadline_when_a_dead_lock_cannot_be_removed(self):
        proc, elapsed = self.scenario(self._HELD + """
fs.writeFileSync(`${lockPath}.takeover`, "");
try { acquireSyncLock(root); console.log("TAKEN"); } catch (error) { console.log(error.message); }
""")
        self.assertIn("still updating", proc.stdout, proc.stderr)
        self.assertLess(elapsed, 8)

    def test_a_lock_is_not_renewed_while_another_launcher_is_taking_it_over(self):
        proc, _ = self.scenario("""
const root = installRoot();
const lockPath = acquireSyncLock(root);
fs.writeFileSync(`${lockPath}.takeover`, "");
const before = fs.readFileSync(lockPath, "utf8");
sleepMs(5);
try { keepLock(lockPath, root); } catch (error) { console.log("stopped"); }
console.log(fs.readFileSync(lockPath, "utf8") === before ? "untouched" : "written over");
fs.rmSync(`${lockPath}.takeover`);
fs.writeFileSync(lockPath, before);
keepLock(lockPath, root);
console.log(fs.readFileSync(lockPath, "utf8") === before ? "not renewed" : "renewed");
""")
        self.assertEqual(proc.stdout.split("\n")[-3:-1], ["untouched", "renewed"], proc.stderr)


_SLOW_NPM = """#!/bin/sh
# Stands in for npm: says when it started and finished, and creates what it would.
echo "$@" >> "$FAKE_NPM_LOG"
[ -e running ] && echo OVERLAP >> "$FAKE_NPM_LOG"
touch running; sleep 1
mkdir -p node_modules/dep-a
rm -f running
exit ${FAKE_NPM_EXIT:-0}
"""


@unittest.skipIf(os.name == "nt", "the stand-in npm is a POSIX shell script")
class DependencyInstallsTakeTurns(_Launcher):

    def setUp(self):
        super().setUp()
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "npm").write_text(_SLOW_NPM, encoding="utf-8")
        (fake / "npm").chmod(0o755)
        self.log = self.tmp / "npm.log"
        self.env = {"FAKE_NPM_LOG": str(self.log), "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}

    def advanced(self, version):
        package = self.package(version)
        advanced = package / "resolve-advanced"
        (advanced / "server").mkdir()
        (advanced / "server" / "index.mjs").write_text("", encoding="utf-8")
        (advanced / "package.json").write_text(json.dumps(
            {"dependencies": {"dep-a": "1"}, "optionalDependencies": {"opt-b": "1"}}), encoding="utf-8")
        (advanced / "package-lock.json").write_text(json.dumps({"for": version}), encoding="utf-8")
        return package

    def lines(self):
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_two_syncs_do_not_install_into_one_folder_at_once(self):
        package = self.advanced("1.0.0")
        env = {**os.environ, **self.env, "HOME": str(self.home),
               "DAVINCI_RESOLVE_MCP_INSTALL_ROOT": str(self.root)}
        running = [subprocess.Popen([NODE, str(package / "bin" / BOOTSTRAP.name), "sync", "--if-needed"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                   for _ in range(3)]
        for proc in running:
            out, _ = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(len(self.lines()), 1, "the same dependencies were installed more than once")

    def test_optional_packages_the_user_added_are_kept_on_upgrade(self):
        self.run_launcher(self.advanced("1.0.0"), "sync", env=self.env)
        self.assertIn("--omit=optional", self.lines()[0])
        (self.root / "resolve-advanced" / "node_modules" / "opt-b").mkdir()
        self.run_launcher(self.advanced("1.1.0"), "sync", env=self.env)
        self.assertEqual(len(self.lines()), 2)
        # npm removes an installed package that its command line omits.
        self.assertNotIn("--omit=optional", self.lines()[1])

    def test_a_failed_update_of_the_dependencies_is_said(self):
        self.run_launcher(self.advanced("1.0.0"), "sync", env=self.env)
        proc = self.run_launcher(self.advanced("1.1.0"), "sync", env={**self.env, "FAKE_NPM_EXIT": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("could not be updated", proc.stdout)


class TheAdvancedBinFindsHoistedPackages(_Launcher):

    def test_a_package_that_only_exports_subpaths_counts_as_installed(self):
        # `npm install davinci-resolve-mcp` puts dependencies above the package.
        packages = self.tmp / "node_modules"
        package = packages / "davinci-resolve-mcp"
        shutil.copytree(BOOTSTRAP.parent, package / "bin")
        (package / "package.json").write_text('{"version": "1.0.0", "type": "module"}', encoding="utf-8")
        server = package / "resolve-advanced" / "server"
        server.mkdir(parents=True)
        (package / "resolve-advanced" / "package.json").write_text(
            '{"dependencies": {"only-subpaths": "1"}}', encoding="utf-8")
        (server / "index.mjs").write_text(
            'export const startServer = () => console.log("STARTED");', encoding="utf-8")

        def start():
            return subprocess.run([NODE, str(package / "bin" / "davinci-resolve-advanced-mcp.mjs")],
                                  capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)

        self.assertIn("only-subpaths", start().stderr)
        (packages / "only-subpaths").mkdir()
        (packages / "only-subpaths" / "package.json").write_text(
            '{"name": "only-subpaths", "exports": {"./server/*": "./server/*.js"}}', encoding="utf-8")
        proc = start()
        self.assertEqual(proc.stdout.strip(), "STARTED", proc.stderr)


if __name__ == "__main__":
    unittest.main()
