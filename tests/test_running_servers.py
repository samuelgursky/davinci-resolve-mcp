"""The list of running servers, and the timeline locks they share through it."""
import contextlib
import gc
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

from src.utils import client_session, resolve_runtime, running_servers, timeline_locks
from tests import _child_python

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANG = 60
TIMELINE = {"id": "uid-a", "name": "A edit"}

SERVER = """
    from src.utils import running_servers
    running_servers.announce("1.2.3", "server")
    print("ready", flush=True)
    sys.stdin.read()
"""
LOCKING_SERVER = """
    from unittest import mock
    from src.utils import client_session, running_servers, timeline_locks
    running_servers.announce("1.2.3", "server")
    class Session: client_params = None
    session = Session()
    me = {"id": client_session._id_for(session), "name": "other-agent"}
    got = timeline_locks.acquire({"id": "uid-a", "name": "A edit"}, None, me, note="grading")
    print("ready" if got["acquired"] else "refused", flush=True)
    for line in sys.stdin:
        print(timeline_locks.release("uid-a", me["id"])["released"], flush=True)
"""


class _Session:
    client_params = None


class RunningServersCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = folder.name
        patch = mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": self.state})
        running_servers.withdraw()
        client_session._reset_for_test()
        timeline_locks._reset_for_test()
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(timeline_locks._reset_for_test)
        self.addCleanup(running_servers.withdraw)
        self.table()
        patch = mock.patch.object(resolve_runtime, "_our_rows", side_effect=lambda rows: rows)
        patch.start()
        self.addCleanup(patch.stop)

    def table(self, *rows):
        patch = mock.patch.object(resolve_runtime, "_process_table", return_value=[
            {"pid": pid, "comm": "python3", "args": args} for pid, args in rows])
        patch.start()
        self.addCleanup(patch.stop)
        return patch

    @contextlib.contextmanager
    def server(self, code=SERVER):
        child = _child_python.start(
            f"import os, sys\nsys.path.insert(0, {REPO!r})\n" + textwrap.dedent(code),
            cwd=self.state, encoding="utf-8", stdin=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            yield child
        finally:
            _child_python.stop(child)
            child.wait(HANG)
            child.stdin.close()
            child.stdout.close()


class ListTests(RunningServersCase):
    def test_every_running_server_is_listed_with_its_version(self):
        running_servers.announce("1.2.3", "control-panel")
        with self.server() as child:
            rows = running_servers.report()["servers"]
            self.assertEqual({(row["pid"], row["version"], row["kind"]) for row in rows},
                             {(child.own_pid, "1.2.3", "server"), (os.getpid(), "1.2.3", "control-panel")})
            self.assertEqual(running_servers.report()["warnings"], [])

    def test_a_killed_server_leaves_the_list_and_its_file_is_tidied_away(self):
        with self.server():
            pass
        self.assertEqual(running_servers.others(), [])
        running_servers.announce("1.2.3")
        self.assertEqual(len(os.listdir(os.path.join(self.state, "run", "servers"))), 1)
        running_servers.withdraw()
        self.assertEqual(os.listdir(os.path.join(self.state, "run", "servers")), [])

    def test_a_reused_process_id_is_not_a_running_server(self):
        folder = running_servers._folder()
        with open(os.path.join(folder, "1-left.json"), "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "version": "0.9"}, handle)
        self.assertEqual(running_servers.others(), [])

    def test_different_versions_are_warned_about(self):
        running_servers.announce("1.3.0")
        with self.server():
            self.assertIn("1.2.3, 1.3.0", " ".join(running_servers.report()["warnings"]))


class OlderVersionTests(RunningServersCase):
    """A version that writes no entry is found in the process table."""

    def checkout(self, name="My Tools/resolve mcp", ours=True):
        utils = Path(self.state, name, "src", "utils")
        utils.mkdir(parents=True)
        if ours:
            (utils / "resolve_connection.py").write_text("", encoding="utf-8")
        (utils.parent / "server.py").write_text('VERSION = "6.0.0"\n', encoding="utf-8")
        return utils.parent / "server.py"

    def test_an_older_server_is_listed_and_warned_about(self):
        script = self.checkout()
        self.table((4242, f"/opt/my python/bin/python3 {script} --full"))
        report = running_servers.report()
        self.assertEqual([(row["pid"], row["version"], row["version_on_disk"]) for row in report["servers"]],
                         [(4242, None, "6.0.0")])
        self.assertIn("4242", report["warnings"][0])
        with self.assertLogs(running_servers.logger, "WARNING") as logged:
            running_servers.start("7.0.0", "server")
            for thread in threading.enumerate():
                if thread.name == "running-servers":
                    thread.join(HANG)
        self.assertIn("4242", " ".join(logged.output))

    def test_other_programs_are_not_taken_for_one(self):
        other = self.checkout("other project", ours=False)
        ours = self.checkout()
        self.table((1, f"python3 {other}"), (2, f"vim {ours}"), (os.getpid(), f"python3 {ours}"),
                   (3, f"python3 {ours}.bak"))
        resolve_runtime._process_table.return_value[1]["comm"] = "vim"
        self.assertEqual(running_servers.report(), {"servers": [], "warnings": []})

    def test_another_users_server_is_none_of_this_users_business(self):
        self.table((4242, f"python3 {self.checkout()}"))
        with mock.patch.object(resolve_runtime, "_our_rows", return_value=[]):
            self.assertEqual(running_servers.report()["servers"], [])

    def test_the_launcher_of_a_listed_server_is_not_a_second_one(self):
        # The python.exe of a Windows venv starts the real one with the same arguments.
        running_servers.announce("7.0.0", "server")
        self.table((os.getppid(), f"python.exe {self.checkout()}"))
        self.assertEqual([row["pid"] for row in running_servers.report()["servers"]], [os.getpid()])

    def test_an_unreadable_process_list_is_not_a_clean_answer(self):
        with mock.patch.object(resolve_runtime, "_process_table", return_value=None):
            self.assertIn("could not be read", running_servers.report()["warnings"][0])


class DoctorTests(RunningServersCase):
    def test_both_doctors_list_the_servers(self):
        from src import cli

        sys.path.insert(0, os.path.join(REPO, "scripts"))
        self.addCleanup(sys.path.remove, os.path.join(REPO, "scripts"))
        import doctor

        with self.server() as child:
            rows = doctor.server_checks()
            self.assertIn(str(child.own_pid), rows[0]["detail"])
            self.assertIn("1.2.3", rows[0]["detail"])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli._cmd_doctor(True), 0)
            self.assertIn("1.2.3", json.loads(out.getvalue())["data"]["running_servers"]["servers"][0]["version"])
        self.assertEqual(doctor.server_checks()[0]["status"], "INFO")


class SharedTimelineLockTests(RunningServersCase):
    def me(self):
        self.session = _Session()
        return {"id": client_session._id_for(self.session), "name": "me"}

    def test_a_timeline_locked_through_another_server_is_locked_here(self):
        me = self.me()
        self.assertFalse(timeline_locks.any_locks())
        with self.server(LOCKING_SERVER) as child:
            self.assertTrue(timeline_locks.any_locks())
            held = timeline_locks.holder("uid-a")
            self.assertEqual((held["client"]["name"], held["server_pid"], held["yours"]),
                             ("other-agent", child.own_pid, False))
            self.assertIsNone(timeline_locks.holder("uid-b"))
            self.assertFalse(timeline_locks.acquire(TIMELINE, None, me)["acquired"])
            self.assertEqual(timeline_locks.release("uid-a", me["id"])["reason"], "held_by_another_client")
            self.assertEqual(timeline_locks.list_locks()["count"], 1)
            child.stdin.write("release\n")
            child.stdin.flush()
            self.assertEqual(child.stdout.readline().strip(), "True")
            self.assertTrue(timeline_locks.acquire(TIMELINE, None, me)["acquired"])  # Control.

    def test_a_crashed_server_holds_no_timeline(self):
        with self.server(LOCKING_SERVER):
            pass
        self.assertFalse(timeline_locks.any_locks())
        self.assertTrue(timeline_locks.acquire(TIMELINE, None, self.me())["acquired"])

    def test_an_idle_holder_elsewhere_loses_the_lock(self):
        entry = {"pid": 4242, "timeline_lock_idle_seconds": 100, "timeline_locks": [
            {"timeline": TIMELINE, "project": None, "client": {"id": "x"}, "locked_at": 0.0, "last_seen": 1000.0}]}
        with mock.patch.object(running_servers, "others", return_value=[entry]):
            self.assertEqual(set(timeline_locks._elsewhere(1050.0)), {"uid-a"})
            self.assertEqual(timeline_locks._elsewhere(1200.0), {})

    def test_a_holder_at_work_keeps_its_published_lock_fresh(self):
        self.assertTrue(timeline_locks.acquire(TIMELINE, None, self.me())["lock"]["seen_by_other_servers"])
        with mock.patch.object(running_servers, "publish") as publish:
            timeline_locks.touch()
            publish.assert_not_called()  # just published
            with mock.patch.object(timeline_locks, "_published_at", 0.0):
                timeline_locks.touch()
            publish.assert_called_once()

    def test_a_lock_still_works_when_it_cannot_be_shared(self):
        with mock.patch.object(running_servers, "run_dir", side_effect=PermissionError("read-only")):
            with self.assertLogs(timeline_locks.logger, "WARNING"):
                got = timeline_locks.acquire(TIMELINE, None, self.me())
        self.assertTrue(got["acquired"])
        self.assertFalse(got["lock"]["seen_by_other_servers"])


class SessionTableTests(unittest.TestCase):
    """The garbage collector may end a session in a thread that holds the table's lock."""

    def setUp(self):
        client_session._reset_for_test()
        self.addCleanup(client_session._reset_for_test)

    def test_a_session_collected_under_the_lock_does_not_hang_the_server(self):
        sessions = [_Session()]
        client_id = client_session._id_for(sessions[0])
        self.assertTrue(client_session.client_record(client_id)["connected"])
        done = threading.Event()

        def collect():
            with client_session._LOCK:
                sessions.clear()
                gc.collect()
            done.set()

        threading.Thread(target=collect, daemon=True).start()
        self.assertTrue(done.wait(10), "deadlock")
        self.assertFalse(client_session.client_record(client_id)["connected"])


if __name__ == "__main__":
    unittest.main()
