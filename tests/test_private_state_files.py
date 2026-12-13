"""Token and lock files are private from the moment they exist.

A file that is written first and restricted afterwards can be read in between,
and one opened by name in a shared folder can be a link to somebody else's file.
"""
import ast
import contextlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import server
from src.utils import page_lock, private_state, resolve_gate

SRC = Path(__file__).resolve().parents[1] / "src"
POSIX = os.name != "nt"


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, "state.json")

    def read(self, path=None):
        with open(path or self.path, encoding="utf-8") as handle:
            return handle.read()

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path


class WritePrivateFileTest(TempDirTest):
    def test_windows_permissions_are_set_before_the_secret_is_written(self):
        seen = []

        def icacls(args, **_kwargs):
            seen.append((self.read(args[1]), args))
            return mock.Mock(returncode=0)

        with mock.patch.object(private_state.sys, "platform", "win32"), \
             mock.patch.object(private_state.subprocess, "run", side_effect=icacls), \
             mock.patch.dict(os.environ, {"USERNAME": "ed", "USERDOMAIN": "STUDIO"}):
            private_state.write_private_file(self.path, "made-up-secret")
        self.assertEqual(len(seen), 1)
        content, args = seen[0]
        self.assertEqual(content, "")
        # A bare name can resolve to a different account of the same name.
        self.assertIn("STUDIO\\ed:F", args)
        self.assertEqual(self.read(), "made-up-secret")

    def test_a_windows_permission_failure_is_logged_and_the_file_still_written(self):
        with mock.patch.object(private_state.sys, "platform", "win32"), \
             mock.patch.object(private_state.subprocess, "run", side_effect=OSError("no icacls")), \
             mock.patch.dict(os.environ, {"USERNAME": "ed"}), \
             self.assertLogs(private_state.logger, "WARNING") as logs:
            private_state.write_private_file(self.path, "made-up-secret")
        self.assertNotIn("made-up-secret", "".join(logs.output))
        self.assertEqual(self.read(), "made-up-secret")

    @unittest.skipUnless(POSIX, "POSIX modes")
    def test_a_file_planted_during_the_write_is_neither_followed_nor_reused(self):
        victim = self.write(os.path.join(self.dir, "victim"), "untouched")
        real_open = os.open

        def plant_then_open(path, *args, **kwargs):
            if path == self.path:
                os.symlink(victim, self.path)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=plant_then_open), \
             contextlib.suppress(OSError):
            private_state.write_private_file(self.path, "made-up-secret")
        self.assertEqual(self.read(victim), "untouched")

    @unittest.skipUnless(POSIX, "POSIX modes")
    def test_an_existing_link_is_replaced_not_followed(self):
        victim = self.write(os.path.join(self.dir, "victim"), "untouched")
        os.symlink(victim, self.path)
        private_state.write_private_file(self.path, "made-up-secret")
        self.assertEqual(self.read(victim), "untouched")
        self.assertFalse(os.path.islink(self.path))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_rewrite_replaces_the_content_and_leaves_no_temp_file(self):
        private_state.write_private_json(self.path, {"token": "one"})
        private_state.write_private_json(self.path, {"token": "two"})
        self.assertIn("two", self.read())
        self.assertEqual(os.listdir(self.dir), ["state.json"])

    def test_a_failed_write_keeps_the_old_file_and_cleans_up(self):
        private_state.write_private_file(self.path, "old")
        with mock.patch.object(private_state.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                private_state.write_private_file(self.path, "new")
        self.assertEqual(self.read(), "old")
        self.assertEqual(os.listdir(self.dir), ["state.json"])


@unittest.skipUnless(POSIX, "POSIX modes and links")
class LockFileTest(TempDirTest):
    """The locks live under fixed names in the temp folder, which is shared on Linux."""

    def setUp(self):
        super().setUp()
        self.victim = self.write(os.path.join(self.dir, "victim"), "untouched")
        self.lock = os.path.join(self.dir, "x.lock")
        old = os.umask(0)
        self.addCleanup(os.umask, old)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    @contextlib.contextmanager
    def gate(self):
        # The gate keeps its descriptors open; give the test its own and close them.
        names = ("_lock_fd", "_fd_path", "_meta_fd", "_meta_fd_path")
        with mock.patch.multiple(resolve_gate, **{name: None for name in names}), \
             mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_LOCK": self.lock}):
            try:
                yield
            finally:
                for fd in (resolve_gate._lock_fd, resolve_gate._meta_fd):
                    if fd is not None:
                        os.close(fd)

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_a_link_is_refused_on_windows_too(self):
        target = os.path.join(self.dir, "target")
        os.symlink(target, target + ".lock")
        with mock.patch.object(os, "O_NOFOLLOW", 0, create=True), self.assertRaises(OSError):
            os.close(private_state.open_private(target + ".lock", os.O_RDWR))
        self.assertFalse(os.path.exists(target))

    def test_gate_files_are_created_private(self):
        with self.gate(), resolve_gate.hold("t"):
            self.assertEqual(self.mode(self.lock), 0o600)
            self.assertEqual(self.mode(self.lock + ".json"), 0o600)
            self.assertEqual(resolve_gate.holder()["label"], "t")

    def test_gate_holder_record_does_not_write_through_a_link(self):
        os.symlink(self.victim, self.lock + ".json")
        with self.gate(), resolve_gate.hold("t"):
            pass
        self.assertEqual(self.read(self.victim), "untouched")

    def test_page_lock_file_is_private(self):
        with mock.patch.object(page_lock, "_LOCKFILE", self.lock), page_lock.page_lock():
            self.assertEqual(self.mode(self.lock), 0o600)
            self.assertIsNotNone(page_lock._fh)

    def test_page_lock_does_not_empty_a_linked_file(self):
        os.symlink(self.victim, self.lock)
        with mock.patch.object(page_lock, "_LOCKFILE", self.lock), page_lock.page_lock():
            pass
        self.assertEqual(self.read(self.victim), "untouched")

    def test_long_operation_record_is_private_and_still_readable(self):
        with self.gate(), resolve_gate.long_resolve_op("export"):
            self.assertEqual(self.mode(self.lock + ".json"), 0o600)
            self.assertEqual(resolve_gate.current_long_op()["label"], "export")


class SharedTempPathTest(unittest.TestCase):
    @unittest.skipUnless(POSIX, "POSIX owners")
    def test_each_user_has_their_own_name_in_a_folder_everybody_shares(self):
        name = "gate.lock"
        with tempfile.TemporaryDirectory() as own, mock.patch.object(tempfile, "tempdir", own):
            self.assertEqual(private_state.shared_temp_path(name), os.path.join(own, name))
            with mock.patch.object(private_state.os, "getuid", return_value=os.getuid() + 1):
                self.assertEqual(private_state.shared_temp_path(name),
                                 os.path.join(own, f"gate_{os.getuid()}.lock"))


@unittest.skipUnless(POSIX, "POSIX modes")
class PanelLogTest(TempDirTest):
    """The panel prints its URL with the token in it, and the launcher logs that."""

    def open_panel(self):
        with mock.patch.dict(os.environ, {"HOME": self.dir}), \
             mock.patch.object(server, "_control_panel_pidfile", return_value=self.path), \
             mock.patch.object(server, "_port_owner_pid", return_value=None), \
             mock.patch.object(server, "_port_accepts_connections", return_value=False), \
             mock.patch.object(server.subprocess, "Popen", side_effect=OSError("not started")) as popen:
            server._open_control_panel({"port": 1, "analysis_root": self.dir})
        return popen.call_args.kwargs["stdout"]

    def test_the_log_is_private_including_one_left_by_an_earlier_version(self):
        log = os.path.join(self.dir, "Documents", "davinci-resolve-mcp-analysis", ".control_panel.log")
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.write(log, "earlier line\n")
                    os.chmod(log, 0o644)
                self.assertIsNot(self.open_panel(), server.subprocess.DEVNULL)
                self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        self.assertEqual(self.read(log), "earlier line\n")


class PrivateCreationGuardTest(unittest.TestCase):
    """New code cannot bring back an open that creates a file others can read or redirect."""

    def test_every_creating_os_open_is_private_and_does_not_follow_links(self):
        offenders = []
        for path in sorted(SRC.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "O_CREAT" not in text:
                continue
            for func in ast.walk(ast.parse(text)):
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = ast.get_source_segment(text, func) or ""
                if "O_CREAT" not in body:
                    continue
                opens = [n for n in ast.walk(func) if isinstance(n, ast.Call)
                         and ast.unparse(n.func) == "os.open"]
                for call in opens:
                    private = len(call.args) > 2 and ast.unparse(call.args[2]) == str(0o600)
                    if not private or not ("O_NOFOLLOW" in body or "O_EXCL" in body):
                        offenders.append(f"{path.relative_to(SRC)}:{call.lineno}")
        self.assertEqual(offenders, [])

    def test_fixed_names_in_the_temp_folder_are_not_opened_for_writing_by_name(self):
        offenders = []
        for path in sorted(SRC.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "gettempdir" not in text:
                continue
            tree = ast.parse(text)
            names = {target.id for node in tree.body if isinstance(node, ast.Assign)
                     and "gettempdir" in ast.unparse(node.value)
                     for target in node.targets if isinstance(target, ast.Name)}
            # `tmp = f"{_SIDECAR}.tmp"` is the same fixed name under another variable.
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and any(
                        isinstance(n, ast.Name) and n.id in names for n in ast.walk(node.value)) \
                        and isinstance(node.value, (ast.JoinedStr, ast.BinOp)):
                    names.add(node.targets[0].id)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and ast.unparse(node.func) == "open"
                        and len(node.args) > 1 and ast.unparse(node.args[0]) in names
                        and ast.unparse(node.args[1]).strip("'\"")[0] in "wax"):
                    offenders.append(f"{path.relative_to(SRC)}:{node.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
