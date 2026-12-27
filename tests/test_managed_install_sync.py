"""The managed install must contain everything the bins it registers import.

Issue #179: `npx davinci-resolve-mcp setup` registered
`davinci-resolve-advanced` in every generated client config, pointing at
`<managed root>/bin/davinci-resolve-advanced-mcp.mjs` — but the bootstrapper's
SYNC_ITEMS never copied `resolve-advanced/`, which that bin imports. The
process died with ERR_MODULE_NOT_FOUND before the MCP handshake and clients
reported only "subprocess closed stdout before responding".

These tests drive the real sync into a temp root rather than restating the
SYNC_ITEMS list, so a future edit that drops the tree again fails here.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.packed_install_smoke import packed_entry  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = PROJECT_ROOT / "bin" / "davinci-resolve-mcp.mjs"
NODE_MIN = (20, 9)


def _node_version(cmd):
    try:
        out = subprocess.run([cmd, "--version"], capture_output=True, text=True,
                             timeout=10, check=False).stdout.strip()
        parts = out.lstrip("v").split(".")
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return None


def _real_node(cmd):
    """The node binary itself, when `cmd` is a wrapper in front of it.

    A version-manager shim on PATH runs the real node only after putting its
    own toolchain directory, which holds a real npm, at the front of the
    child's PATH. The provisioning tests below put a fake npm first on PATH;
    behind such a shim the real npm wins, and they fail on a registry 404 for
    their fixture package instead of testing provisioning. Running node by its
    own path keeps the PATH the test set.
    """
    try:
        real = subprocess.run([cmd, "-e", "process.stdout.write(process.execPath)"],
                              capture_output=True, text=True, timeout=10,
                              check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return cmd
    return real if real and os.path.isfile(real) else cmd


def find_node():
    """A Node >= the repo floor, or None.

    The default `node` on a developer machine is routinely older than the
    floor (nvm's default lags), and under an old Node the advanced bin exits
    on the version check before reaching the layout preflight these tests are
    about — which would make them pass for the wrong reason.
    """
    on_path = shutil.which("node")
    if on_path and (_node_version(on_path) or (0, 0)) >= NODE_MIN:
        return _real_node(on_path)
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    best = None
    if nvm_dir.is_dir():
        for entry in nvm_dir.iterdir():
            candidate = entry / "bin" / "node"
            if not candidate.exists():
                continue
            version = _node_version(str(candidate))
            if version and version >= NODE_MIN and (best is None or version > best[0]):
                best = (version, str(candidate))
    return best[1] if best else None


NODE = find_node()
requires_node = unittest.skipIf(
    NODE is None, f"needs Node >= {NODE_MIN[0]}.{NODE_MIN[1]}")


@requires_node
class ManagedSyncTest(unittest.TestCase):
    """`davinci-resolve-mcp sync` produces a root the advanced bin can boot from."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "managed"
        cls.sync()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def sync(cls, root=None):
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(root or cls.root)
        # --no-deps keeps the test offline: it exercises the file sync, not npm.
        return subprocess.run(
            [NODE, str(BOOTSTRAP), "sync", "--no-deps"],
            capture_output=True, text=True, env=env, timeout=300, check=False)

    def test_managed_root_receives_the_tree_the_advanced_bin_imports(self):
        entry = self.root / "resolve-advanced" / "server" / "index.mjs"
        self.assertTrue(
            entry.is_file(),
            f"{entry} is missing — the advanced bin imports exactly this path")

    def test_managed_root_receives_the_advanced_dependency_manifest(self):
        # install.py and the bin both read this file to learn which deps are
        # required; without it neither can tell a bootable root from a broken one.
        manifest = self.root / "resolve-advanced" / "package.json"
        self.assertTrue(manifest.is_file())
        with open(manifest, "r", encoding="utf-8") as fh:
            self.assertTrue(json.load(fh).get("dependencies"))

    def test_managed_root_receives_the_knowledge_corpus(self):
        # src/utils/knowledge.py builds its index from whatever directories are
        # on disk and skips an absent one without complaint, so a root synced
        # without the skills served guides and kernels only and looked whole.
        sys.path.insert(0, str(PROJECT_ROOT))
        from src.utils import knowledge

        for directory in (knowledge.SKILLS_DIR, knowledge.GUIDES_DIR, knowledge.KERNELS_DIR):
            relative = directory.relative_to(knowledge.REPO_ROOT)
            with self.subTest(directory=str(relative)):
                self.assertTrue(
                    (self.root / relative).is_dir(),
                    f"{relative} is indexed by the knowledge tool but was not synced")
        for skill in sorted(knowledge.SKILLS_DIR.glob("*/SKILL.md")):
            relative = skill.relative_to(knowledge.REPO_ROOT)
            with self.subTest(skill=str(relative)):
                self.assertTrue((self.root / relative).is_file())

    def test_managed_root_receives_the_python_requirements(self):
        # install.py installs pyaaf2 from this file and skips the step silently
        # when it is absent, which turned off offline AAF preview with no error.
        self.assertTrue((self.root / "requirements.txt").is_file())

    def test_sync_does_not_copy_a_dev_checkout_node_modules(self):
        # A developer's resolve-advanced/node_modules holds optional native
        # deps built for their platform+ABI. Copying those into a managed
        # install is slow and ships binaries that may not load there.
        if not (PROJECT_ROOT / "resolve-advanced" / "node_modules").is_dir():
            self.skipTest("no dev node_modules to copy in the first place")
        self.assertFalse((self.root / "resolve-advanced" / "node_modules").exists())

    def test_resync_preserves_provisioned_dependencies(self):
        # A sync replaces the tree this directory lives in. If it took the
        # directory with it, provisioned deps would be gone after the next
        # update and nothing on the server path installs them again. Its own root, so the
        # sentinel does not leak into the sibling tests' shared install.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "managed"
            self.sync(root)
            modules = root / "resolve-advanced" / "node_modules" / "sentinel-pkg"
            modules.mkdir(parents=True)
            (modules / "package.json").write_text('{"name":"sentinel-pkg"}', encoding="utf-8")
            self.sync(root)
            self.assertTrue(
                (modules / "package.json").is_file(),
                "re-syncing wiped provisioned Node deps out of the managed install")
            # ...and the tree itself is still refreshed around it.
            self.assertTrue(
                (root / "resolve-advanced" / "server" / "index.mjs").is_file())


def _make_package(parent, version):
    """A stand-in for an installed npm package: the real launcher, no `.git`.

    The launcher treats a git checkout as always out of date (its files change
    without its version changing), so the version rules can only be exercised
    from a package directory. SYNC_ITEMS entries with no source are skipped, so
    the launcher, a manifest, and the two files that mark an install are enough.
    """
    package = Path(parent) / f"package-{version}"
    (package / "bin").mkdir(parents=True)
    (package / "src").mkdir()
    shutil.copy2(BOOTSTRAP, package / "bin" / BOOTSTRAP.name)
    (package / "package.json").write_text(
        json.dumps({"name": "davinci-resolve-mcp", "version": version}), encoding="utf-8")
    (package / "install.py").write_text("print('stub install.py')\n", encoding="utf-8")
    (package / "src" / "server.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
    return package


@requires_node
class SyncDecisionTest(unittest.TestCase):
    """When a launcher copies the managed install, and when it leaves it alone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "managed"
        self.addCleanup(self._tmp.cleanup)

    def run_launcher(self, package, *args, env=None):
        full_env = dict(os.environ)
        full_env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        full_env.update(env or {})
        return subprocess.run(
            [NODE, str(package / "bin" / BOOTSTRAP.name), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=full_env, timeout=120, check=False)

    def marker(self):
        return json.loads((self.root / ".davinci-resolve-mcp-managed.json").read_text(encoding="utf-8"))

    def installed_version(self):
        return (self.root / "src" / "server.py").read_text(encoding="utf-8").strip()

    def plant_sentinel(self):
        # A file only a re-copy removes: the tree is swapped whole.
        sentinel = self.root / "src" / "SENTINEL"
        sentinel.write_text("left by the test", encoding="utf-8")
        return sentinel

    def test_first_sync_records_a_finished_install(self):
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps", "--if-needed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.marker()["version"], "1.0.0")
        self.assertIs(self.marker()["complete"], True)

    def test_the_same_version_is_not_copied_again(self):
        package = _make_package(self.tmp, "1.0.0")
        self.run_launcher(package, "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        self.run_launcher(package, "sync", "--no-deps", "--if-needed")
        self.assertTrue(sentinel.exists(), "a launch at the installed version re-copied the install")

    def test_plain_sync_is_still_a_repair(self):
        package = _make_package(self.tmp, "1.0.0")
        self.run_launcher(package, "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        self.run_launcher(package, "sync", "--no-deps")
        self.assertFalse(sentinel.exists(), "`sync` no longer repairs an install at the same version")

    def test_a_newer_launcher_upgrades(self):
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        self.run_launcher(_make_package(self.tmp, "1.1.0"), "sync", "--no-deps", "--if-needed")
        self.assertFalse(sentinel.exists())
        self.assertEqual(self.marker()["version"], "1.1.0")
        self.assertEqual(self.installed_version(), "VERSION = '1.1.0'")

    def test_an_older_launcher_keeps_the_newer_install(self):
        self.run_launcher(_make_package(self.tmp, "2.0.0"), "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        older = _make_package(self.tmp, "1.0.0")
        for args in (("sync", "--no-deps", "--if-needed"), ("sync", "--no-deps")):
            with self.subTest(args=args):
                proc = self.run_launcher(older, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(sentinel.exists(), "an older launcher overwrote a newer install")
                self.assertEqual(self.marker()["version"], "2.0.0")
                self.assertIn("newer than this launcher", proc.stderr)
                # stdout is the JSON-RPC channel on the server path.
                self.assertNotIn("newer than this launcher", proc.stdout)

    def test_force_is_the_way_to_downgrade(self):
        self.run_launcher(_make_package(self.tmp, "2.0.0"), "sync", "--no-deps")
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps", "--force")
        self.assertEqual(self.marker()["version"], "1.0.0")
        self.assertEqual(self.installed_version(), "VERSION = '1.0.0'")

    def test_an_unfinished_sync_is_redone_even_when_it_was_newer(self):
        self.run_launcher(_make_package(self.tmp, "2.0.0"), "sync", "--no-deps")
        marker_path = self.root / ".davinci-resolve-mcp-managed.json"
        marker = self.marker()
        marker["complete"] = False
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps", "--if-needed")
        self.assertEqual(self.marker()["version"], "1.0.0")
        self.assertIs(self.marker()["complete"], True)

    def test_a_marker_from_before_this_field_is_synced_once(self):
        package = _make_package(self.tmp, "1.0.0")
        self.run_launcher(package, "sync", "--no-deps")
        marker_path = self.root / ".davinci-resolve-mcp-managed.json"
        marker = self.marker()
        del marker["complete"]
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        sentinel = self.plant_sentinel()
        self.run_launcher(package, "sync", "--no-deps", "--if-needed")
        self.assertFalse(sentinel.exists())
        self.assertIs(self.marker()["complete"], True)

    def test_a_live_lock_is_waited_for_then_reported(self):
        self.root.mkdir()
        lock = self.root / ".davinci-resolve-mcp-sync.lock"
        import time
        # This test process is alive for the whole run, so the lock is live.
        lock.write_text(json.dumps({"pid": os.getpid(), "startedAt": int(time.time() * 1000)}),
                        encoding="utf-8")
        (self.root / ".davinci-resolve-mcp-managed.json").write_text("{}", encoding="utf-8")
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps",
                                 env={"DAVINCI_RESOLVE_MCP_SYNC_LOCK_WAIT_MS": "400"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("still updating", proc.stderr)
        self.assertFalse((self.root / "src").exists(), "the launcher copied without holding the lock")
        self.assertTrue(lock.exists(), "the launcher removed a lock it did not own")

    def test_a_dead_holders_lock_is_taken_over(self):
        self.root.mkdir()
        lock = self.root / ".davinci-resolve-mcp-sync.lock"
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        import time
        lock.write_text(json.dumps({"pid": dead.pid, "startedAt": int(time.time() * 1000)}),
                        encoding="utf-8")
        (self.root / ".davinci-resolve-mcp-managed.json").write_text("{}", encoding="utf-8")
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIs(self.marker()["complete"], True)
        self.assertFalse(lock.exists())

    def test_a_root_holding_only_a_lock_is_still_ours(self):
        # The lock exists before the marker does. A second first-launch, or the
        # launch after a crash in that window, must not be told the directory
        # belongs to someone else.
        self.root.mkdir()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (self.root / ".davinci-resolve-mcp-sync.lock").write_text(
            json.dumps({"pid": dead.pid, "startedAt": 0}), encoding="utf-8")
        (self.root / ".sync-staging-999").mkdir()
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps", "--if-needed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("non-managed", proc.stderr)
        self.assertIs(self.marker()["complete"], True)

    def test_a_directory_that_is_not_an_install_is_still_refused(self):
        self.root.mkdir()
        (self.root / "somebody-elses-file.txt").write_text("not ours", encoding="utf-8")
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("non-managed", proc.stderr)
        self.assertTrue((self.root / "somebody-elses-file.txt").exists())

    def test_a_prerelease_and_its_final_are_not_the_same_install(self):
        self.run_launcher(_make_package(self.tmp, "1.0.0-rc.1"), "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps", "--if-needed")
        self.assertFalse(sentinel.exists(), "a final release did not replace its release candidate")
        self.assertEqual(self.marker()["version"], "1.0.0")

    def test_a_release_candidate_launcher_keeps_the_final(self):
        # If these two compared as "different, so replace", a launcher of each
        # would overwrite the other's install on every start.
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0-rc.2"), "sync", "--no-deps", "--if-needed")
        self.assertTrue(sentinel.exists(), "a release candidate replaced its own final release")
        self.assertEqual(self.marker()["version"], "1.0.0")
        self.assertIn("newer than this launcher", proc.stderr)

    def test_release_candidates_are_ordered(self):
        rc2 = _make_package(self.tmp, "1.0.0-rc.2")
        self.run_launcher(rc2, "sync", "--no-deps")
        self.run_launcher(_make_package(self.tmp, "1.0.0-rc.10"), "sync", "--no-deps", "--if-needed")
        self.assertEqual(self.marker()["version"], "1.0.0-rc.10", "rc.10 was not treated as newer than rc.2")
        self.run_launcher(rc2, "sync", "--no-deps", "--if-needed")
        self.assertEqual(self.marker()["version"], "1.0.0-rc.10")

    def _bulky(self, version, files=2500):
        package = _make_package(self.tmp, version)
        bulk = package / "src" / "bulk"
        bulk.mkdir()
        for index in range(files):
            (bulk / f"module_{index}.py").write_text("x = 1\n" * 40, encoding="utf-8")
        return package

    def test_a_launcher_that_loses_the_lock_stops(self):
        # A holder whose lock is taken mid-copy (a laptop that slept) must not
        # carry on installing over the new holder, and must not release or
        # remove a lock that is no longer its own.
        import time
        package = self._bulky("1.0.0")
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        proc = subprocess.Popen([NODE, str(package / "bin" / BOOTSTRAP.name), "sync", "--no-deps"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        lock = self.root / ".davinci-resolve-mcp-sync.lock"
        deadline = time.time() + 30
        # Wait for the launcher's lock to be complete, not merely created: it
        # creates the file and then writes it, and truncating it in between
        # interleaves the two writes. Then swap it whole, as a new holder's
        # file would be, never by rewriting it in place.
        while proc.poll() is None and time.time() < deadline:
            try:
                if json.loads(lock.read_text(encoding="utf-8")).get("token"):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.002)
        foreign = json.dumps({"pid": os.getpid(), "startedAt": int(time.time() * 1000),
                              "token": "held-by-the-test"})
        try:
            staged = lock.with_name(lock.name + ".test")
            staged.write_text(foreign, encoding="utf-8")
            os.replace(staged, lock)
        except OSError:
            pass
        _, stderr = proc.communicate(timeout=120)
        if proc.returncode == 0:
            self.skipTest("the sync finished before the lock could be replaced")
        self.assertIn("lost the update lock", stderr.decode("utf-8", "replace"))
        self.assertEqual(lock.read_text(encoding="utf-8"), foreign,
                         "the launcher removed or rewrote a lock it no longer held")
        self.assertIsNot(self.marker().get("complete"), True)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX permissions and a non-root user")
    def test_a_failed_update_keeps_provisioned_dependencies_and_heals(self):
        # Make the swap inside resolve-advanced impossible. The update fails; the
        # dependencies nothing on the server path would reinstall are still
        # there; the install is marked unfinished; the next launch repairs it.
        self.run_launcher(self._advanced_package("1.0.0"), "sync", "--no-deps")
        provisioned = self._provision()
        advanced = self.root / "resolve-advanced"
        newer = self._advanced_package("1.1.0")
        advanced.chmod(0o555)
        try:
            failed = self.run_launcher(newer, "sync", "--no-deps", "--if-needed")
        finally:
            advanced.chmod(0o755)
        self.assertNotEqual(failed.returncode, 0, "an update that could not write reported success")
        self.assertTrue(provisioned.is_file(), "a failed update lost provisioned Node dependencies")
        self.assertIsNot(self.marker().get("complete"), True)
        self.assertEqual([entry.name for entry in self.root.iterdir() if entry.name.startswith(".sync-")], [])

        healed = self.run_launcher(newer, "sync", "--no-deps", "--if-needed")
        self.assertEqual(healed.returncode, 0, healed.stderr)
        self.assertTrue(provisioned.is_file())
        self.assertIs(self.marker()["complete"], True)
        self.assertEqual((advanced / "server" / "index.mjs").read_text(encoding="utf-8").strip(), "// 1.1.0")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX permissions and a non-root user")
    def test_an_unwritable_root_fails_at_once(self):
        import time
        self.root.mkdir()
        (self.root / ".davinci-resolve-mcp-managed.json").write_text("{}", encoding="utf-8")
        self.root.chmod(0o555)
        try:
            started = time.time()
            proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
            elapsed = time.time() - started
        finally:
            self.root.chmod(0o755)
        self.assertNotEqual(proc.returncode, 0)
        self.assertLess(elapsed, 15, "the launcher spun waiting on a lock it could never create")

    def test_many_launchers_meeting_a_dead_lock_leave_a_whole_install(self):
        # All of them judge the same lock abandoned at the same moment. If two
        # could take it, one would clear the other's scratch directory mid-copy.
        import time
        package = self._bulky("1.0.0", files=400)
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        command = [NODE, str(package / "bin" / BOOTSTRAP.name), "sync", "--no-deps"]
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        for _ in range(4):
            self.root.mkdir(exist_ok=True)
            (self.root / ".davinci-resolve-mcp-sync.lock").write_text(
                json.dumps({"pid": dead.pid, "startedAt": int(time.time() * 1000), "token": "dead"}),
                encoding="utf-8")
            running = [subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE) for _ in range(8)]
            failures = []
            for proc in running:
                _, stderr = proc.communicate(timeout=180)
                if proc.returncode != 0:
                    failures.append(stderr.decode("utf-8", "replace")[-300:])
            self.assertEqual(failures, [])
            self.assertEqual(len(list((self.root / "src" / "bulk").iterdir())), 400)
            self.assertIs(self.marker()["complete"], True)

    def test_launchers_starting_together_on_a_fresh_root_copy_once(self):
        # The server path: everyone but the first waits, then finds it done.
        package = self._bulky("1.0.0", files=400)
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        command = [NODE, str(package / "bin" / BOOTSTRAP.name), "sync", "--no-deps", "--if-needed"]
        running = [subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE) for _ in range(6)]
        failures = []
        for proc in running:
            _, stderr = proc.communicate(timeout=180)
            if proc.returncode != 0:
                failures.append(stderr.decode("utf-8", "replace")[-300:])
        self.assertEqual(failures, [])
        self.assertEqual(len(list((self.root / "src" / "bulk").iterdir())), 400)
        self.assertIs(self.marker()["complete"], True)

    def test_an_install_missing_a_shipped_item_is_healed(self):
        package = _make_package(self.tmp, "1.0.0")
        (package / "docs").mkdir()
        (package / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
        self.run_launcher(package, "sync", "--no-deps")
        shutil.rmtree(self.root / "docs")
        self.run_launcher(package, "sync", "--no-deps", "--if-needed")
        self.assertTrue((self.root / "docs" / "guide.md").is_file(),
                        "a same-version install missing a shipped directory was left as it was")

    def _advanced_package(self, version):
        package = _make_package(self.tmp, version)
        server = package / "resolve-advanced" / "server"
        server.mkdir(parents=True)
        (server / "index.mjs").write_text(f"// {version}\n", encoding="utf-8")
        (package / "resolve-advanced" / "package.json").write_text("{}", encoding="utf-8")
        return package

    def _provision(self):
        modules = self.root / "resolve-advanced" / "node_modules" / "sentinel-pkg"
        modules.mkdir(parents=True)
        (modules / "package.json").write_text('{"name":"sentinel-pkg"}', encoding="utf-8")
        return modules / "package.json"

    def test_an_upgrade_replaces_the_tree_around_provisioned_dependencies(self):
        self.run_launcher(self._advanced_package("1.0.0"), "sync", "--no-deps")
        provisioned = self._provision()
        stale = self.root / "resolve-advanced" / "removed-in-1.1.txt"
        stale.write_text("old", encoding="utf-8")
        self.run_launcher(self._advanced_package("1.1.0"), "sync", "--no-deps", "--if-needed")
        self.assertTrue(provisioned.is_file(), "the upgrade lost provisioned Node dependencies")
        self.assertEqual((self.root / "resolve-advanced" / "server" / "index.mjs")
                         .read_text(encoding="utf-8").strip(), "// 1.1.0")
        self.assertFalse(stale.exists(), "a file the new version no longer ships was left behind")

    def test_the_copy_only_path_gives_the_same_result(self):
        # What the launcher falls back to when a rename is refused (Windows
        # will not move a directory with an open file in it).
        copy_only = {"DAVINCI_RESOLVE_MCP_SYNC_COPY_ONLY": "1"}
        self.run_launcher(self._advanced_package("1.0.0"), "sync", "--no-deps", env=copy_only)
        provisioned = self._provision()
        sentinel = self.plant_sentinel()
        proc = self.run_launcher(self._advanced_package("1.1.0"), "sync", "--no-deps", "--if-needed",
                                 env=copy_only)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(provisioned.is_file())
        self.assertFalse(sentinel.exists())
        self.assertEqual(self.installed_version(), "VERSION = '1.1.0'")
        self.assertIs(self.marker()["complete"], True)

    def test_the_server_path_keeps_stdout_for_the_protocol(self):
        # `server` runs the installed src/server.py. The stub prints one line;
        # anything else on stdout would be read by a client as JSON-RPC.
        newer = _make_package(self.tmp, "2.0.0")
        (newer / "src" / "server.py").write_text("print('{\"from\": \"2.0.0\"}')\n", encoding="utf-8")
        self.run_launcher(newer, "sync", "--no-deps")
        proc = self.run_launcher(_make_package(self.tmp, "1.0.0"), "server",
                                 env={"DAVINCI_RESOLVE_MCP_PYTHON": sys.executable})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), '{"from": "2.0.0"}')
        self.assertIn("newer than this launcher", proc.stderr)

    def test_a_sync_leaves_no_scratch_directories(self):
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        leftovers = [entry.name for entry in self.root.iterdir()
                     if entry.name.startswith(".sync-") or entry.name.endswith(".lock")]
        self.assertEqual(leftovers, [])

    def test_doctor_does_not_rewrite_an_existing_install(self):
        self.run_launcher(_make_package(self.tmp, "1.0.0"), "sync", "--no-deps")
        sentinel = self.plant_sentinel()
        proc = self.run_launcher(_make_package(self.tmp, "1.1.0"), "doctor",
                                 env={"DAVINCI_RESOLVE_MCP_PYTHON": sys.executable})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(sentinel.exists(), "doctor replaced the install it was asked to diagnose")
        self.assertEqual(self.marker()["version"], "1.0.0")
        self.assertIn("does not update it", proc.stdout)

    def test_simultaneous_launchers_leave_a_whole_install(self):
        package = _make_package(self.tmp, "1.0.0")
        # Enough files that a copy takes long enough to overlap another.
        bulk = package / "src" / "bulk"
        bulk.mkdir()
        for index in range(400):
            (bulk / f"module_{index}.py").write_text("x = 1\n" * 50, encoding="utf-8")
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        command = [NODE, str(package / "bin" / BOOTSTRAP.name), "sync", "--no-deps"]
        for _ in range(3):
            running = [subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE) for _ in range(6)]
            failures = []
            for proc in running:
                _, stderr = proc.communicate(timeout=120)
                if proc.returncode != 0:
                    failures.append(stderr.decode("utf-8", "replace")[-300:])
            self.assertEqual(failures, [])
            self.assertEqual(len(list((self.root / "src" / "bulk").iterdir())), 400)
            self.assertIs(self.marker()["complete"], True)


# Loaded into the launcher before it runs. Refuses renames the way Windows does
# when another process has the file open, and says which platform it is.
_REFUSE_RENAMES = """
const fs = require("node:fs");
const path = require("node:path");
const plan = JSON.parse(process.env.TEST_REFUSE_RENAMES);
Object.defineProperty(process, "platform", { value: plan.platform });
const rename = fs.renameSync;
let refused = 0;
fs.renameSync = (from, to) => {
  const isMarker = path.basename(to) === ".davinci-resolve-mcp-managed.json";
  if (isMarker !== (plan.which === "marker")) {
    return rename(from, to);
  }
  const refuse = plan.times === null || refused < plan.times;
  fs.appendFileSync(plan.log, refuse ? "refused\\n" : "renamed\\n");
  if (refuse) {
    refused += 1;
    const error = new Error(`${plan.code}: simulated refusal, rename '${from}' -> '${to}'`);
    error.code = plan.code;
    throw error;
  }
  refused = 0; // the next marker write is refused as often again
  return rename(from, to);
};
"""


@requires_node
class RefusedRenameTest(unittest.TestCase):
    """A rename Windows refuses for a moment does not end the launcher.

    Simulated, so it runs everywhere: Windows answers EPERM (or EACCES, EBUSY)
    to a rename onto a file another process has open, and another launcher
    reads the marker without holding the lock.
    """

    MARKER = ".davinci-resolve-mcp-managed.json"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "managed"
        self.package = _make_package(self.tmp, "1.0.0")
        self.shim = self.tmp / "refuse-renames.cjs"
        self.shim.write_text(_REFUSE_RENAMES, encoding="utf-8")

    def sync(self, code="EPERM", times=None, platform="win32", which="marker"):
        """Run `sync`; `times` is refusals per rename, None for every time."""
        log = self.tmp / "renames.log"
        log.write_text("", encoding="utf-8")
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(self.root)
        env["TEST_REFUSE_RENAMES"] = json.dumps({
            "code": code, "times": times, "platform": platform, "which": which, "log": str(log)})
        proc = subprocess.run(
            [NODE, "--require", str(self.shim), str(self.package / "bin" / BOOTSTRAP.name),
             "sync", "--no-deps"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120, check=False)
        return proc, log.read_text(encoding="utf-8").split()

    def assert_no_scratch(self):
        self.assertEqual([entry.name for entry in self.root.iterdir()
                          if entry.name.startswith(".sync-")], [])

    def assert_whole_install(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        marker = json.loads((self.root / self.MARKER).read_text(encoding="utf-8"))
        self.assertIs(marker["complete"], True)
        self.assertTrue((self.root / "src" / "server.py").is_file())
        self.assert_no_scratch()

    def test_a_marker_another_process_has_open_is_tried_again(self):
        for code in ("EPERM", "EACCES", "EBUSY"):
            with self.subTest(code=code):
                shutil.rmtree(self.root, ignore_errors=True)
                proc, renames = self.sync(code=code, times=3)
                self.assert_whole_install(proc)
                # Both writes: "started" before the copy, "complete" after it.
                self.assertEqual(renames, (["refused"] * 3 + ["renamed"]) * 2)

    def test_a_refusal_that_persists_is_reported_as_it_was(self):
        import time
        started = time.monotonic()
        proc, renames = self.sync()
        elapsed = time.monotonic() - started
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("EPERM: simulated refusal, rename '", proc.stderr)
        self.assertGreater(len(renames), 1, "never tried again")
        self.assertLess(elapsed, 15, "kept trying a rename that was never going to work")
        self.assertFalse((self.root / self.MARKER).exists())
        self.assert_no_scratch()

    def test_other_platforms_and_other_errors_fail_on_the_first_try(self):
        for platform, code in (("linux", "EPERM"), ("darwin", "EACCES"), ("win32", "ENOSPC")):
            with self.subTest(platform=platform, code=code):
                shutil.rmtree(self.root, ignore_errors=True)
                proc, renames = self.sync(code=code, platform=platform)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"{code}: simulated refusal, rename '", proc.stderr)
                self.assertEqual(renames, ["refused"])
                self.assert_no_scratch()

    def test_refused_swaps_are_copied_instead(self):
        # The renames that swap items in need no retry: a refusal there is
        # already answered by copying in place.
        first, _ = self.sync(times=0)
        self.assert_whole_install(first)
        sentinel = self.root / "src" / "SENTINEL"
        sentinel.write_text("left by the test", encoding="utf-8")
        proc, renames = self.sync(which="swap")
        self.assert_whole_install(proc)
        self.assertIn("refused", renames)
        self.assertNotIn("renamed", renames)
        self.assertFalse(sentinel.exists(), "the refused swap left the old tree in place")


@requires_node
class CheckoutAlwaysSyncsTest(unittest.TestCase):
    """A development checkout is re-copied on every launch, version or not."""

    def setUp(self):
        if not (PROJECT_ROOT / ".git").exists():
            self.skipTest("not a git checkout (an exported tree is treated as a package)")

    def _launch(self, root):
        env = dict(os.environ)
        env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(root)
        proc = subprocess.run([NODE, str(BOOTSTRAP), "sync", "--no-deps", "--if-needed"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=300, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_an_edited_checkout_reaches_the_managed_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "managed"
            self._launch(root)
            sentinel = root / "src" / "SENTINEL"
            sentinel.write_text("left by the test", encoding="utf-8")
            self._launch(root)
            self.assertFalse(
                sentinel.exists(),
                "a launch from a git checkout skipped the copy because the version matched")

    def test_a_checkout_behind_the_installed_version_still_runs_its_own_code(self):
        # An old branch or a bisect: the developer's tree, not the newer install.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "managed"
            self._launch(root)
            marker_path = root / ".davinci-resolve-mcp-managed.json"
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            marker["version"] = "999.0.0"
            marker_path.write_text(json.dumps(marker), encoding="utf-8")
            sentinel = root / "src" / "SENTINEL"
            sentinel.write_text("left by the test", encoding="utf-8")
            self._launch(root)
            self.assertFalse(sentinel.exists())
            self.assertNotEqual(
                json.loads(marker_path.read_text(encoding="utf-8"))["version"], "999.0.0")


_FAKE_NPM = """#!/bin/sh
# Stands in for npm: records that it ran and creates what `npm install` would.
echo "$@" >> "$FAKE_NPM_LOG"
mkdir -p node_modules/dep-a node_modules/dep-b
exit ${FAKE_NPM_EXIT:-0}
"""


@requires_node
@unittest.skipIf(os.name == "nt", "the stand-in npm is a POSIX shell script")
class ProvisionFollowsTheLockfileTest(unittest.TestCase):
    """Dependencies are installed again when the lockfile they came from changes.

    `node_modules` is kept across an update of the tree around it, and "every
    dependency directory exists" was the whole test for "already provisioned".
    So shipping a lockfile changed nothing for an install that upgraded: it kept
    the previous release's dependencies indefinitely.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.root = self.tmp / "managed"
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        npm = fake_bin / "npm"
        npm.write_text(_FAKE_NPM, encoding="utf-8")
        npm.chmod(0o755)
        self.log = self.tmp / "npm.log"
        self.env = {
            "DAVINCI_RESOLVE_MCP_INSTALL_ROOT": str(self.root),
            "FAKE_NPM_LOG": str(self.log),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        }

    def package(self, version, lock_marker):
        package = _make_package(self.tmp, version)
        advanced = package / "resolve-advanced"
        (advanced / "server").mkdir(parents=True)
        (advanced / "server" / "index.mjs").write_text("// stub\n", encoding="utf-8")
        (advanced / "package.json").write_text(
            json.dumps({"dependencies": {"dep-a": "^1.0.0", "dep-b": "^1.0.0"}}), encoding="utf-8")
        (advanced / "package-lock.json").write_text(json.dumps({"marker": lock_marker}), encoding="utf-8")
        return package

    def sync(self, package, **extra):
        env = dict(os.environ)
        env.update(self.env)
        env.update(extra)
        return subprocess.run([NODE, str(package / "bin" / BOOTSTRAP.name), "sync"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=120, check=False)

    def installs(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.is_file() else []

    def test_the_first_sync_installs_and_the_next_does_not(self):
        package = self.package("1.0.0", "lock-one")
        first = self.sync(package)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(self.installs()), 1)
        self.assertIn("--omit=optional", self.installs()[0])
        self.sync(package)
        self.assertEqual(len(self.installs()), 1, "an unchanged lockfile was installed from twice")

    def test_a_new_lockfile_is_installed_from(self):
        self.sync(self.package("1.0.0", "lock-one"))
        self.sync(self.package("1.1.0", "lock-two"))
        self.assertEqual(len(self.installs()), 2,
                         "the upgrade kept the previous release's dependencies")
        # ...and once it has been, the same lockfile is not installed from again.
        self.sync(self.package("1.2.0", "lock-two"))
        self.assertEqual(len(self.installs()), 2)

    def test_dependencies_from_before_the_record_existed_are_installed_once(self):
        package = self.package("1.0.0", "lock-one")
        self.sync(package)
        (self.root / "resolve-advanced" / "node_modules" / ".davinci-resolve-mcp-lock").unlink()
        self.sync(package)
        self.sync(package)
        self.assertEqual(len(self.installs()), 2)

    def test_a_failed_reinstall_is_tried_again_and_does_not_break_what_is_there(self):
        self.sync(self.package("1.0.0", "lock-one"))
        newer = self.package("1.1.0", "lock-two")
        failed = self.sync(newer, FAKE_NPM_EXIT="1")
        # The dependencies already there still boot the server, so this is a
        # working install, and the launcher says so.
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertIn("Advanced server (Node): ready", failed.stdout)
        self.sync(newer)
        self.assertEqual(len(self.installs()), 3, "a failed install was recorded as done")
        self.sync(newer)
        self.assertEqual(len(self.installs()), 3)

    def test_a_package_with_no_lockfile_installs_once_as_before(self):
        package = self.package("1.0.0", "unused")
        (package / "resolve-advanced" / "package-lock.json").unlink()
        self.sync(package)
        self.sync(package)
        self.assertEqual(len(self.installs()), 1)


class PackedFileListTest(unittest.TestCase):
    """The npm tarball must carry what the managed install then copies out of it.

    SYNC_ITEMS copies from the package root, so a path that `files` in
    package.json leaves out is absent for an npm user even though the sync of a
    checkout (above) finds it. These tests ask npm for the real file list.
    """

    @classmethod
    def setUpClass(cls):
        npm = shutil.which("npm")
        if npm is None:
            raise unittest.SkipTest("needs npm")
        proc = subprocess.run(
            [npm, "pack", "--dry-run", "--json", "--ignore-scripts"],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=300, check=False)
        # A failing pack is a broken manifest, which is the thing under test:
        # skipping here would turn it quiet instead of red.
        if proc.returncode != 0:
            raise AssertionError(f"npm pack --dry-run failed: {proc.stderr[-600:]}")
        cls.packed = {entry["path"] for entry in packed_entry(proc.stdout)["files"]}

    def test_every_indexed_skill_is_packed(self):
        sys.path.insert(0, str(PROJECT_ROOT))
        from src.utils import knowledge

        skills = sorted(knowledge.SKILLS_DIR.glob("*/SKILL.md"))
        self.assertTrue(skills, "no skills found in the checkout; the test would pass vacuously")
        for skill in skills:
            relative = skill.relative_to(knowledge.REPO_ROOT).as_posix()
            with self.subTest(skill=relative):
                if skill.parent.name in knowledge._REPO_SKILLS:
                    # About working on this repository, not operating Resolve:
                    # left out of the package on purpose, as the plugin does.
                    self.assertNotIn(relative, self.packed)
                else:
                    self.assertIn(relative, self.packed)

    def test_python_requirements_are_packed(self):
        self.assertIn("requirements.txt", self.packed)

    def test_every_sync_item_is_packed(self):
        # A SYNC_ITEMS entry with nothing behind it in the tarball is copied
        # from a checkout and silently skipped from an npm install.
        source = BOOTSTRAP.read_text(encoding="utf-8")
        block = source.split("const SYNC_ITEMS = [", 1)[1].split("];", 1)[0]
        items = [line.strip().strip(",").strip('"') for line in block.splitlines()
                 if line.strip().startswith('"')]
        self.assertIn("src", items, "SYNC_ITEMS was not parsed")
        for item in items:
            with self.subTest(item=item):
                self.assertTrue(
                    any(path == item or path.startswith(item + "/") for path in self.packed),
                    f"SYNC_ITEMS copies {item!r} but the npm package does not contain it")


@requires_node
class AdvancedBinPreflightTest(unittest.TestCase):
    """An unbootable install must name the fix, not raise ERR_MODULE_NOT_FOUND."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "managed"
        (self.root / "bin").mkdir(parents=True)
        shutil.copy2(PROJECT_ROOT / "bin" / "davinci-resolve-advanced-mcp.mjs",
                     self.root / "bin")
        shutil.copy2(PROJECT_ROOT / "package.json", self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def run_bin(self, *args):
        return subprocess.run(
            [NODE, str(self.root / "bin" / "davinci-resolve-advanced-mcp.mjs"), *args],
            capture_output=True, text=True, timeout=60, check=False)

    def test_version_still_answers_without_the_server_tree(self):
        # --version/--help must not depend on the layout: they are what a user
        # reaches for when the server will not start.
        result = self.run_bin("--version")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.strip())

    def test_missing_tree_reports_the_repair_command(self):
        result = self.run_bin()
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot start", result.stderr)
        self.assertIn("resolve-advanced", result.stderr)
        self.assertIn("davinci-resolve-mcp setup", result.stderr)
        self.assertNotIn("ERR_MODULE_NOT_FOUND", result.stderr)

    def test_the_failure_never_writes_to_stdout(self):
        # stdout is the JSON-RPC channel; a diagnostic there corrupts the
        # handshake instead of explaining it.
        self.assertEqual(self.run_bin().stdout, "")


class AdvancedConfigEntryTest(unittest.TestCase):
    """install.py must not register a bin this install cannot boot."""

    def setUp(self):
        import install
        self.install = install
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "install"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "server.py").write_text("", encoding="utf-8")
        (self.root / "bin").mkdir()
        self.server_path = self.root / "src" / "server.py"

    def tearDown(self):
        self._tmp.cleanup()

    def _write_advanced_tree(self, deps, *, install_into=None):
        adv = self.root / "resolve-advanced"
        (adv / "server").mkdir(parents=True, exist_ok=True)
        (adv / "server" / "index.mjs").write_text("", encoding="utf-8")
        (adv / "package.json").write_text(
            json.dumps({"dependencies": {d: "^1.0.0" for d in deps}}), encoding="utf-8")
        for dep in (install_into or []):
            (adv / "node_modules" / dep).mkdir(parents=True, exist_ok=True)

    def test_no_tree_falls_back_to_npx(self):
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertEqual(entry["command"], "npx")
        self.assertIn("davinci-resolve-advanced-mcp", entry["args"])

    def test_tree_without_deps_falls_back_to_npx(self):
        self._write_advanced_tree(["zod"])
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertEqual(entry["command"], "npx")

    def test_provisioned_tree_uses_the_managed_bin(self):
        self._write_advanced_tree(["zod"], install_into=["zod"])
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertNotEqual(entry["command"], "npx")
        self.assertIn("davinci-resolve-advanced-mcp.mjs", entry["args"][0])

    def test_hoisted_deps_also_count_as_bootable(self):
        # A plain `npm install davinci-resolve-mcp` hoists deps to the package
        # root rather than into resolve-advanced/node_modules.
        self._write_advanced_tree(["zod"])
        (self.root / "node_modules" / "zod").mkdir(parents=True)
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertNotEqual(entry["command"], "npx")

    def test_scoped_dep_is_checked_by_its_full_name(self):
        self._write_advanced_tree(["@modelcontextprotocol/sdk"])
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertEqual(entry["command"], "npx")
        self._write_advanced_tree(["@modelcontextprotocol/sdk"],
                                  install_into=["@modelcontextprotocol/sdk"])
        entry = self.install.build_advanced_entry(str(self.server_path))
        self.assertNotEqual(entry["command"], "npx")

    def test_npx_fallback_pins_the_package_version(self):
        entry = self.install.build_advanced_entry(str(self.server_path))
        pinned = [a for a in entry["args"] if a.startswith("davinci-resolve-mcp@")]
        self.assertEqual(len(pinned), 1)
        self.assertNotEqual(pinned[0], "davinci-resolve-mcp@latest")

    def test_fallback_still_pins_the_aaf_probe_interpreter(self):
        entry = self.install.build_advanced_entry(str(self.server_path), "/venv/bin/python")
        self.assertEqual(entry["env"]["AAF_PROBE_PYTHON"], "/venv/bin/python")


if __name__ == "__main__":
    unittest.main()
