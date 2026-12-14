"""The locks live in one private folder, whatever each server's temp folder is.

Clients start servers with temp folders of their own, so a lock kept there let
two servers drive one Resolve at the same time. Versions from before the move
still look in the temp folder, so a server takes that lock as well.
"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from src.utils import page_lock, private_state, resolve_gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANG = 60

HOLD_GATE = """
    from src.utils import resolve_gate
    with resolve_gate.hold("first server"):
        print("held", flush=True)
        sys.stdin.read()
"""
TRY_GATE = """
    from src.utils import resolve_gate
    try:
        with resolve_gate.hold("second server", timeout=0.3):
            print("entered")
    except resolve_gate.ResolveGateBusy as exc:
        print("busy:", exc)
"""
HOLD_PAGE = """
    from src.utils import page_lock
    with page_lock.page_lock():
        print("held", flush=True)
        sys.stdin.read()
"""
TRY_PAGE = """
    from src.utils import page_lock
    try:
        with page_lock.page_lock():
            print("entered")
    except page_lock.PageLockBusy:
        print("busy:")
"""
#: What a version from before the move does: one lock, in its own temp folder.
OLD_VERSION = """
    from src.utils import resolve_gate
    from src.utils.private_state import open_private, shared_temp_path
    fd = open_private(shared_temp_path("davinci_resolve_mcp_gate.lock"), os.O_RDWR)
    got = resolve_gate._try_lock(fd)
    with open(shared_temp_path("davinci_resolve_mcp_gate.lock.json"), "w", encoding="utf-8") as handle:
        handle.write('{"label": "old server call", "pid": %d, "started_at": 0}' % os.getpid())
    print("held" if got else "busy:", flush=True)
    sys.stdin.read()
"""


class LockHomeCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.realpath(folder.name)
        for name in ("state", "temp-a", "temp-b"):
            os.mkdir(os.path.join(self.dir, name))

    def env(self, temp):
        env = {key: value for key, value in os.environ.items() if not key.startswith("RESOLVE_MCP_GATE")}
        path = os.path.join(self.dir, temp)
        env.update(TMPDIR=path, TEMP=path, TMP=path, RESOLVE_MCP_GATE_TIMEOUT="0.3",
                   DAVINCI_RESOLVE_MCP_STATE_DIR=os.path.join(self.dir, "state"))
        return env

    def argv(self, code):
        return [sys.executable, "-c",
                f"import os, sys\nsys.path.insert(0, {REPO!r})\n" + textwrap.dedent(code)]

    @contextlib.contextmanager
    def running(self, code, temp):
        child = subprocess.Popen(self.argv(code), env=self.env(temp), cwd=self.dir, text=True, encoding="utf-8",
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(), "held")
            yield child
        finally:
            child.stdin.close()
            child.wait(HANG)
            child.stdout.close()

    def answer(self, code, temp):
        done = subprocess.run(self.argv(code), env=self.env(temp), cwd=self.dir, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", timeout=HANG)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()


class OneHomeTests(LockHomeCase):
    def test_servers_with_different_temp_folders_never_both_hold_resolve(self):
        with self.running(HOLD_GATE, "temp-a"):
            answer = self.answer(TRY_GATE, "temp-b")
            self.assertIn("busy:", answer)
            self.assertIn("first server", answer)
        self.assertEqual(self.answer(TRY_GATE, "temp-b"), "entered")  # Control: free again.

    def test_servers_with_different_temp_folders_never_both_hold_the_page(self):
        with self.running(HOLD_PAGE, "temp-a"):
            self.assertIn("busy:", self.answer(TRY_PAGE, "temp-b"))
        self.assertEqual(self.answer(TRY_PAGE, "temp-b"), "entered")


class OlderVersionTests(LockHomeCase):
    def test_a_new_server_waits_for_an_old_one(self):
        with self.running(OLD_VERSION, "temp-a"):
            answer = self.answer(TRY_GATE, "temp-a")
            self.assertIn("busy:", answer)
            self.assertIn("old server call", answer)
        self.assertEqual(self.answer(TRY_GATE, "temp-a"), "entered")

    def test_an_old_server_waits_for_a_new_one(self):
        with self.running(HOLD_GATE, "temp-a"):
            self.assertEqual(self.answer(OLD_VERSION, "temp-a"), "busy:")


    def test_a_server_stopped_by_an_old_one_says_so_to_the_next(self):
        slow = HOLD_GATE.replace("hold(\"first server\")", "hold(\"first server\", timeout=60)").replace(
            "from src.utils import resolve_gate", "from src.utils import resolve_gate\n    print('starting', flush=True)")
        with self.running(OLD_VERSION, "temp-a"):
            waiting = subprocess.Popen(self.argv(slow), env=self.env("temp-a"), cwd=self.dir, text=True,
                                       encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                self.assertEqual(waiting.stdout.readline().strip(), "starting")
                deadline = time.monotonic() + HANG
                answer = ""
                while "older version" not in answer and time.monotonic() < deadline:
                    answer = self.answer(TRY_GATE, "temp-a")
                self.assertIn("older version", answer)
            finally:
                waiting.kill()
                waiting.wait(HANG)
                waiting.stdin.close()
                waiting.stdout.close()

    def test_an_old_servers_long_operation_is_waited_for(self):
        # It runs background jobs without holding its lock, and says so only in its record.
        with self.here() as temp:
            record = os.path.join(temp, os.path.basename(private_state.shared_temp_path(
                "davinci_resolve_mcp_gate.lock", temp)) + ".json")
            with open(record, "w", encoding="utf-8") as handle:
                json.dump({"long_op": {"label": "old render", "pid": os.getppid(), "started_at": time.time()}}, handle)
            self.assertEqual(resolve_gate.current_long_op()["label"], "old render")
            with self.assertRaises(resolve_gate.ResolveGateBusy):
                with resolve_gate.long_resolve_op("new render", timeout=0.1):
                    pass
            os.remove(record)
            with resolve_gate.long_resolve_op("new render"):
                with open(record, encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle)["long_op"]["label"], "new render")
            self.assertIsNone(resolve_gate.current_long_op())

    @contextlib.contextmanager
    def here(self):
        """This process as a server with the state folder and temp-a of the test."""
        temp = os.path.join(self.dir, "temp-a")
        env = dict(self.env("temp-a"))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tempfile, "tempdir", temp), \
                mock.patch.multiple(resolve_gate, _lock_fd=None, _fd_path=None, _meta_fd=None, _meta_fd_path=None):
            try:
                yield temp
            finally:
                for fd in (resolve_gate._lock_fd, resolve_gate._meta_fd):
                    if fd is not None:
                        os.close(fd)

    def test_an_old_lock_that_cannot_be_opened_does_not_stop_this_server(self):
        with self.here() as temp:
            os.mkdir(private_state.shared_temp_path("davinci_resolve_mcp_gate.lock", temp))
            with resolve_gate.hold("t"):
                self.assertTrue(resolve_gate.held_by_current_thread())

    def test_a_state_folder_that_cannot_be_used_stops_the_call(self):
        # Going on without the lock would let two servers drive Resolve.
        with self.here():
            blocked = os.path.join(self.dir, "state", "run")
            with open(blocked, "w", encoding="utf-8"):
                pass
            with self.assertRaises(OSError) as refused, resolve_gate.hold("t"):
                self.fail("entered without a lock")
            self.assertIn("DAVINCI_RESOLVE_MCP_STATE_DIR", str(refused.exception))
            self.assertFalse(resolve_gate.held_by_current_thread())
            os.remove(blocked)
            with resolve_gate.hold("t"):  # Control: usable again.
                pass


class WhereTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name

    def test_both_the_usual_temp_folder_and_this_servers_own_are_looked_at(self):
        own, usual = os.path.join(self.dir, "own"), os.path.join(self.dir, "usual")
        os.mkdir(own)
        os.mkdir(usual)
        env = {k: v for k, v in os.environ.items() if k != "DAVINCI_RESOLVE_MCP_STATE_DIR"}
        with mock.patch.object(tempfile, "tempdir", own), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(private_state, "_usual_temp_folder", return_value=usual):
            self.assertEqual({os.path.dirname(p) for p in private_state.earlier_lock_paths("x.lock")}, {own, usual})
        with mock.patch.object(tempfile, "tempdir", own), \
                mock.patch.object(private_state, "_usual_temp_folder", return_value=own):
            self.assertEqual(len(private_state.earlier_lock_paths("x.lock")), 1)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX owners")
    def test_another_users_lock_file_is_left_alone(self):
        path = os.path.join(self.dir, "x.lock")
        os.close(private_state.open_private(path, os.O_RDWR))
        with mock.patch.object(private_state.os, "getuid", return_value=os.getuid() + 1):
            self.assertIsNone(private_state.open_earlier(path))
        fd = private_state.open_earlier(path)
        self.assertIsNotNone(fd)
        os.close(fd)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX modes")
    def test_the_run_folder_is_private(self):
        with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": self.dir}):
            path = private_state.run_dir()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)

    def test_a_moved_gate_lock_moves_the_page_lock_too(self):
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_LOCK": os.path.join(self.dir, "g.lock")}), \
                page_lock.page_lock():
            self.assertEqual(os.listdir(self.dir), ["g.lock.page"])


class NoLockInTheTempFolderGuard(unittest.TestCase):
    """What running servers share belongs in the run folder."""

    #: Knows where earlier versions keep their locks.
    ALLOWED = {"src/utils/private_state.py"}

    def test_nothing_else_meets_in_the_temp_folder(self):
        found = []
        for folder, _dirs, files in os.walk(os.path.join(REPO, "src")):
            for name in files:
                path = os.path.join(folder, name)
                rel = os.path.relpath(path, REPO).replace(os.sep, "/")
                if not name.endswith(".py") or rel in self.ALLOWED:
                    continue
                with open(path, encoding="utf-8") as handle:
                    for number, line in enumerate(handle, 1):
                        if "shared_temp_path" in line or ("gettempdir()" in line and ("lock" in line or "pid" in line)):
                            found.append(f"{rel}:{number}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
