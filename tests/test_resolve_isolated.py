"""Behind a flag, Resolve is reached from a child process that can be ended when a call never returns.

The child is real and loads a fake `DaVinciResolveScript` (tests/fake_resolve.py behind it),
which writes down every call it gets and holds the ones a test parks, for good.
"""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from src import server
from src.granular import common
from src.utils import bridge_deadlines, change_journal, resolve_connection, resolve_gate, resolve_observer

REPO = Path(__file__).resolve().parents[1]
FLAG = "RESOLVE_MCP_ISOLATED_CONNECTION"
#: How long the test waits for things that have to happen. Never a thing it measures.
HANG = 60
#: The limit given to reads and changes here, after which the child is ended.
LIMIT = 3.0

_FAKE_MODULE = '''
import ctypes, importlib.util, json, os, subprocess, sys, time

FOLDER = os.environ["FAKE_RESOLVE_FOLDER"]
_spec = importlib.util.spec_from_file_location("fake_resolve", {fake!r})
fake_resolve = importlib.util.module_from_spec(_spec)
sys.modules["fake_resolve"] = fake_resolve
_spec.loader.exec_module(fake_resolve)
if os.path.exists(os.path.join(FOLDER, "short limits")):
    from src.utils import bridge_deadlines, resolve_isolated_child
    bridge_deadlines.READ_SECONDS = resolve_isolated_child._GRACE_SECONDS = 1.0
if os.environ.get("FAKE_RESOLVE_CHATTY"):
    print("a library that writes to standard output" * 4000)

def note(name, args):
    with open(os.path.join(FOLDER, "calls.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps([os.getpid(), name, [str(a) for a in args]]) + "\\n")
    if os.path.exists(os.path.join(FOLDER, "die " + name)):
        os._exit(3)
    if os.path.exists(os.path.join(FOLDER, "park " + name)):
        helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], stdin=subprocess.DEVNULL)
        with open(os.path.join(FOLDER, "helper"), "w", encoding="utf-8") as handle:
            handle.write(str(helper.pid))
        open(os.path.join(FOLDER, "parked"), "w", encoding="utf-8").close()
        if os.path.exists(os.path.join(FOLDER, "hold python")):
            # A library that never gives Python back: no other thread of this process runs.
            hold = ctypes.PyDLL("kernel32").Sleep if os.name == "nt" else ctypes.PyDLL(None).sleep
            while True:
                hold(60000 if os.name == "nt" else 60)
        while True:
            time.sleep(60)

class Resolve(fake_resolve.FakeResolve):
    def _call(self, key, owner, method, args):
        note(key, args)
        return super()._call(key, owner, method, args)

def scriptapp(*args):
    note("scriptapp", args)
    if os.path.exists(os.path.join(FOLDER, "not running")):
        return None
    return Resolve()
'''


def alive(pid):
    return resolve_gate._pid_alive(pid)


class _Isolated(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix="isolated_")
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name)
        modules = self.folder / "api" / "Modules"
        modules.mkdir(parents=True)
        (modules / "DaVinciResolveScript.py").write_text(
            _FAKE_MODULE.format(fake=str(REPO / "tests" / "fake_resolve.py")), encoding="utf-8")
        # First on the child's path twice over, so that the real library is never the one found.
        self.env = {FLAG: "1", "FAKE_RESOLVE_FOLDER": str(self.folder), "PYTHONPATH": str(modules),
                    "RESOLVE_SCRIPT_API": str(self.folder / "api"),
                    "RESOLVE_MCP_CHANGE_JOURNAL_DIR": str(self.folder / "journal")}
        self.enter(mock.patch.dict(os.environ, self.env))
        for name in ("RESOLVE_SCRIPT_HOST", "DAVINCI_RESOLVE_BRIDGE"):
            os.environ.pop(name, None)
        self.enter(mock.patch.object(bridge_deadlines, "READ_SECONDS", LIMIT))
        self.enter(mock.patch.object(bridge_deadlines, "CHANGE_SECONDS", LIMIT))
        self.addCleanup(self.end_child)
        self.in_process = mock.Mock(name="DaVinciResolveScript")
        self.in_process.scriptapp.side_effect = AssertionError("connected from the server's own process")

    def enter(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def end_child(self):
        from src.utils import resolve_isolated

        resolve_isolated.close()
        helper = self.folder / "helper"
        if helper.exists() and alive(pid := int(helper.read_text(encoding="utf-8"))):
            os.kill(pid, signal.SIGTERM)

    def connect(self):
        resolve = resolve_connection.connect_resolve(self.in_process)
        self.assertIsNotNone(resolve)
        return resolve

    def park(self, name):
        (self.folder / f"park {name}").touch()

    def release(self, name):
        (self.folder / f"park {name}").unlink()

    def calls(self, name=None):
        path = self.folder / "calls.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [row for row in rows if name in (None, row[1])]

    def wait_for(self, condition, what):
        deadline = time.monotonic() + HANG
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"never happened: {what}")
            time.sleep(0.05)

    def in_thread(self, call):
        """(thread, box): what `call` returned or raised ends up in the box."""
        box = []

        def run():
            try:
                box.append(call())
            except Exception as exc:
                box.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, box


class ParkedCallTest(_Isolated):
    def test_a_read_that_never_returns_ends_its_process_and_the_next_call_works(self):
        project = self.connect().GetProjectManager().GetCurrentProject()
        self.park("Project.GetName")
        with self.assertRaises(RuntimeError) as caught:
            project.GetName()
        self.assertEqual(caught.exception.code, "bridge_timeout")
        self.assertEqual(caught.exception.details["stuck"]["call"], "GetName")
        self.assertIn("summary", caught.exception.details["observed"])
        [(pid, _, _)] = self.calls("Project.GetName")  # asked once, not again by itself
        self.wait_for(lambda: not alive(pid), "the stuck process ended")
        helper = int((self.folder / "helper").read_text(encoding="utf-8"))
        self.wait_for(lambda: not alive(helper), "a program it had started ended with it")

        self.release("Project.GetName")
        self.assertEqual(self.connect().GetProjectManager().GetCurrentProject().GetName(), "Show")
        self.assertNotEqual(self.calls("Project.GetName")[-1][0], pid)

    def test_a_change_that_never_returns_is_sent_once_and_its_outcome_is_unknown(self):
        timeline = self.connect().GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        self.park("Timeline.SetName")
        (self.folder / "hold python").touch()
        with self.assertRaises(RuntimeError) as caught:
            change_journal.run("timeline.set_name", {}, lambda: timeline.SetName("New"), start=True)
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertTrue(caught.exception.outcome_unknown)
        self.assertEqual(caught.exception.details["stuck"]["call"], "SetName")
        self.assertEqual([entry["outcome"] for entry in change_journal.entries()], ["unknown"])
        self.release("Timeline.SetName")
        self.connect().GetProjectManager().GetCurrentProject().GetName()
        self.assertEqual(len(self.calls("Timeline.SetName")), 1)

    def test_objects_from_before_never_reach_another_object(self):
        resolve = self.connect()
        timeline = resolve.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        self.park("Project.GetName")
        with self.assertRaises(RuntimeError):
            resolve.GetProjectManager().GetCurrentProject().GetName()
        self.release("Project.GetName")
        fresh = self.connect()
        before = len(self.calls())
        for old in (lambda: timeline.SetName("Wrong"), lambda: resolve.GetVersionString(), lambda: timeline.GetName()):
            with self.assertRaises(RuntimeError) as caught:
                old()
            self.assertEqual(caught.exception.code, "stale_handle")
            self.assertIn("GetName", str(caught.exception))
        self.assertEqual(len(self.calls()), before, "an old object reached Resolve")
        project = fresh.GetProjectManager().GetCurrentProject()
        with self.assertRaises(RuntimeError) as caught:
            project.SetCurrentTimeline(timeline)
        self.assertEqual(caught.exception.code, "stale_handle")
        self.assertEqual(self.calls("Project.SetCurrentTimeline"), [])

    def test_a_process_that_dies_in_a_change_is_not_asked_again(self):
        timeline = self.connect().GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        (self.folder / "die Timeline.SetName").touch()
        with self.assertRaises(RuntimeError) as caught:
            timeline.SetName("New")
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(caught.exception.details["process_ended"]["call"], "SetName")
        self.assertEqual(self.connect().GetVersionString(), "19.1.3.7")
        self.assertEqual(len(self.calls("Timeline.SetName")), 1)

    def test_a_tool_that_hides_the_error_still_says_the_outcome_is_unknown(self):
        timeline = self.connect().GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        self.park("Timeline.SetName")

        def tool():
            try:
                timeline.SetName("New")
            except Exception:
                return {"error": {"message": "failed", "code": "UNSPECIFIED", "retryable": True}}
        answer = change_journal.run("timeline.set_name", {}, tool, start=True)
        self.assertIn("SetName was sent to Resolve and never answered", " ".join(answer["warnings"]))
        self.assertEqual((answer["error"]["code"], answer["error"]["retryable"]), ("OUTCOME_UNKNOWN", False))
        self.assertEqual([entry["outcome"] for entry in change_journal.entries()], ["unknown"])

    def test_connecting_has_a_limit_too(self):
        from src.utils import resolve_isolated

        self.park("scriptapp")
        # Long enough for the child to get as far as the call on a slow machine.
        with mock.patch.object(resolve_isolated, "START_SECONDS", 10.0), self.assertRaises(RuntimeError) as caught:
            resolve_connection.connect_resolve(self.in_process)
        self.assertEqual(caught.exception.code, "bridge_timeout")
        for pid, _, _ in self.calls("scriptapp"):
            self.wait_for(lambda: not alive(pid), "the process that could not connect ended")


class ServerTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.enter(mock.patch.object(server, "resolve", None))
        self.enter(mock.patch.object(server, "dvr_script", self.in_process))
        self.enter(mock.patch.object(server, "get_resolve", server._get_resolve_unpatched))
        self.enter(mock.patch.object(server, "_launch_resolve", side_effect=AssertionError("launched Resolve")))
        self.enter(mock.patch.object(server, "resolve_is_running", return_value=True))

    def add_marker(self):
        params = {"frame": 10, "color": "Blue", "name": "n", "note": "", "duration": 1}
        return server._call_under_gate("timeline_markers.add", lambda: server.timeline_markers("add", params))

    def test_status_answers_while_a_change_is_parked_and_the_change_is_made_once(self):
        self.assertTrue(server._call_under_gate(
            "project_manager.get_current", lambda: server.project_manager("get_current")))
        self.enter(mock.patch.object(bridge_deadlines, "CHANGE_SECONDS", 12.0))
        self.park("Timeline.AddMarker")
        thread, box = self.in_thread(self.add_marker)
        self.wait_for(lambda: self.calls("Timeline.AddMarker") or box, "the change reached Resolve")
        facts = server.resolve_control("observe")
        self.assertEqual(facts["connection"]["working_on"]["call"], "AddMarker", facts["connection"])
        self.assertTrue(thread.is_alive(), box)
        thread.join(HANG)
        [answer] = box
        self.assertEqual(answer["error"]["code"], "OUTCOME_UNKNOWN", answer)
        self.assertEqual(answer["error"]["state"]["stuck"]["call"], "AddMarker")
        self.assertIn("summary", answer["error"]["state"]["observed"])
        self.assertEqual([entry["outcome"] for entry in change_journal.entries()], ["unknown"])
        self.assertEqual(server.resolve_control("observe")["connection"]["last_stuck"]["call"], "AddMarker")

        self.release("Timeline.AddMarker")
        got = server._call_under_gate("timeline_markers.get_all", lambda: server.timeline_markers("get_all"))
        self.assertNotIn("error", got)
        self.assertEqual(len(self.calls("Timeline.AddMarker")), 1)

    def test_control_an_ordinary_change_and_read_go_through(self):
        self.assertNotIn("error", self.add_marker())
        got = server._call_under_gate("timeline_markers.get_all", lambda: server.timeline_markers("get_all"))
        self.assertIn("10", json.dumps(got))
        self.assertEqual(len({pid for pid, _, _ in self.calls()}), 1, "one process served every call")
        self.assertNotIn(os.getpid(), {pid for pid, _, _ in self.calls()})

    def test_the_other_server_and_the_panel_use_it_too(self):
        from src import analysis_dashboard

        self.enter(mock.patch.object(common, "resolve", None))
        self.enter(mock.patch.object(common, "dvr_script", self.in_process))
        real = getattr(common, "_try_connect_unpatched", common._try_connect)
        self.assertEqual(real().GetVersionString(), "19.1.3.7")
        with mock.patch.dict(sys.modules, {"DaVinciResolveScript": self.in_process}):
            resolve, error = analysis_dashboard._connect_resolve_read_only()
        self.assertIsNone(error)
        self.assertEqual(resolve.GetVersionString(), "19.1.3.7")
        self.assertEqual(len(self.calls("scriptapp")), 1, "a live child is used again")


class LifetimeTest(_Isolated):
    _SERVER = """
        import sys, time
        sys.path.insert(0, {repo!r})
        from src.utils import resolve_connection
        resolve = resolve_connection.connect_resolve(object())
        print(resolve.GetVersionString(), flush=True)
        {then}
        time.sleep(600)
    """

    def kill_the_server(self, then):
        code = textwrap.dedent(self._SERVER.format(repo=str(REPO), then=then))
        owner = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                 env={**os.environ, "FAKE_RESOLVE_CHATTY": "1"})
        try:
            self.assertEqual(owner.stdout.readline().strip(), "19.1.3.7")
            [(pid, _, _)] = self.calls("scriptapp")
            self.assertTrue(alive(pid))
            if then != "pass":
                self.wait_for((self.folder / "parked").exists, "the call was parked")
        finally:
            owner.kill()
            owner.wait()
            owner.stdout.close()
        self.wait_for(lambda: not alive(pid), "the child ended with its server")

    def test_the_child_ends_when_the_server_is_killed(self):
        self.kill_the_server("pass")

    def test_also_in_the_middle_of_a_call_that_never_returns(self):
        self.park("Resolve.GetCurrentPage")
        self.kill_the_server("resolve.GetCurrentPage()")

    def test_also_when_the_library_keeps_python_from_running(self):
        self.park("Resolve.GetCurrentPage")
        (self.folder / "hold python").touch()
        (self.folder / "short limits").touch()
        self.kill_the_server("resolve.GetCurrentPage()")

    def test_a_resolve_that_is_not_running_leaves_no_child(self):
        (self.folder / "not running").touch()
        self.assertIsNone(resolve_connection.connect_resolve(self.in_process))
        [(pid, _, _)] = self.calls("scriptapp")
        self.wait_for(lambda: not alive(pid), "the child ended")

    def test_network_mode_reaches_the_configured_host(self):
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "127.0.0.1", "RESOLVE_SCRIPT_TIMEOUT": "4"}):
            self.connect()
        self.assertEqual(self.calls("scriptapp")[0][2], ["Resolve", "127.0.0.1", "4.0"])

    def test_nobody_without_the_token_is_answered(self):
        from src.utils import resolve_bridge_client, resolve_isolated

        self.connect()
        transport = resolve_isolated._current
        with mock.patch.object(transport, "_token", "x" * 48), self.assertRaises(RuntimeError) as caught:
            transport.request("call", {"target": "resolve", "method": "GetVersionString", "args": []})
        self.assertEqual(caught.exception.code, "unauthorized")
        self.assertIsInstance(transport, resolve_bridge_client.BridgeTransport)
        if os.name != "nt":
            folder = os.path.dirname(transport._address)
            self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700, "other users can reach the socket")
            self.end_child()
            self.assertFalse(os.path.exists(folder))


class OffByDefaultTest(_Isolated):
    def test_without_the_flag_no_process_is_started(self):
        handle = object()
        self.in_process.scriptapp.side_effect = None
        self.in_process.scriptapp.return_value = handle
        for value in (None, "", "0", "false", "no", "off"):
            with self.subTest(value=value), mock.patch.dict(os.environ), \
                    mock.patch.object(subprocess, "Popen", side_effect=AssertionError("started a process")):
                os.environ.pop(FLAG)
                if value is not None:
                    os.environ[FLAG] = value
                self.assertIs(resolve_connection.connect_resolve(self.in_process), handle)
        with mock.patch.dict(os.environ):
            os.environ.pop(FLAG)
            self.assertNotIn("connection", resolve_observer.observe())

    def test_the_in_app_bridge_comes_first_when_it_is_asked_for(self):
        with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_BRIDGE": "1"}), \
                mock.patch.object(resolve_connection.bridge_client, "connect", return_value="bridge") as connect:
            self.assertEqual(resolve_connection.connect_resolve(self.in_process), "bridge")
        connect.assert_called_once_with()
        self.assertEqual(self.calls(), [])


class OneDoorTest(unittest.TestCase):
    """A direct connection made anywhere else would stay in the server's own process."""

    @staticmethod
    def direct_connections(tree):
        return [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", None)) == "scriptapp"]

    def test_only_the_connection_module_connects(self):
        found = {}
        for path in sorted((REPO / "src").rglob("*.py")):
            lines = self.direct_connections(ast.parse(path.read_text(encoding="utf-8")))
            if lines:
                found[path.relative_to(REPO).as_posix()] = len(lines)
        self.assertEqual(found, {"src/utils/resolve_connection.py": 2})

    def test_the_guard_sees_a_new_one(self):
        tree = ast.parse("import DaVinciResolveScript as d\nr = d.scriptapp('Resolve')")
        self.assertEqual(self.direct_connections(tree), [2])


if __name__ == "__main__":
    unittest.main()
