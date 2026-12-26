"""Opening the control panel from chat, and ending only a panel we started.

Two faults, both measured offline:

* With default arguments the launch could not succeed. The tool call held the
  Resolve gate while it waited 4 s for the panel to accept a connection, and the
  panel read the current Resolve project, which needs that same gate, before it
  started listening. It waited 30 s, so the launcher always gave up first.
* `force_restart` sent SIGTERM to whatever program owned the port, and
  `close_control_panel` and the panel's "stop transport" button signalled the pid
  in their record without checking it was still the process they started.

Every process signalled here is one this file started, on a free ephemeral port.
The panel's default port is never used: a real panel may be running on it.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import src.analysis_dashboard as dash
from src import server
from src.utils import proc as proc_utils
from src.utils import resolve_gate

REPO = Path(__file__).resolve().parent.parent

LISTENER = (
    "import socket, sys, time\n"
    "s = socket.socket()\n"
    "s.bind(('127.0.0.1', int(sys.argv[1])))\n"
    "s.listen()\n"
    "print('ready', flush=True)\n"
    "time.sleep(120)\n"
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_listener(test: unittest.TestCase, port: int) -> subprocess.Popen:
    """A program that is not a control panel, listening on `port`."""
    child = subprocess.Popen(
        [sys.executable, "-c", LISTENER, str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )

    def stop() -> None:
        if child.poll() is None:
            child.kill()
        child.wait(10)
        if child.stdout:
            child.stdout.close()

    test.addCleanup(stop)
    line = child.stdout.readline().decode("utf-8", "replace").strip()
    if line != "ready":
        raise AssertionError(f"listener did not start: {line!r}")
    return child


def _wait_exit(child: subprocess.Popen, seconds: float = 5.0) -> bool:
    try:
        child.wait(seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


def _message(result: dict) -> str:
    err = result.get("error")
    return err.get("message", "") if isinstance(err, dict) else str(err or "")


def _stop_pid(pid: int) -> None:
    try:
        os.kill(pid, 15)
    except OSError:
        pass
    if os.name == "nt":
        deadline = time.monotonic() + 5
        while proc_utils.windows_pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)


class _Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.pidfile = os.path.join(self.tmp.name, "control_panel.json")
        patcher = mock.patch.object(server, "_control_panel_pidfile", return_value=self.pidfile)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.port = _free_port()

    def _own_port(self, child: subprocess.Popen) -> None:
        """Answer port-owner lookups from `child` instead of lsof (absent on some CI hosts)."""
        def owner(host, port, timeout=3.0):
            if port == self.port and child.poll() is None:
                return child.pid
            return None
        patcher = mock.patch.object(server, "_port_owner_pid", side_effect=owner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record(self, pid: int, **overrides) -> dict:
        token = "tok-recorded"
        identity = proc_utils.process_identity(pid) or {}
        state = {
            "pid": pid, "port": self.port, "host": "127.0.0.1",
            "url": f"http://127.0.0.1:{self.port}/#token={token}", "token": token,
            "token_id": server._control_panel_token_id(token),
            "process_start": identity.get("start"),
            "process_command": identity.get("command"),
        }
        state.update(overrides)
        with open(self.pidfile, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        return state

    def _launch(self, **params) -> dict:
        params.setdefault("port", self.port)
        params.setdefault("analysis_root", os.path.join(self.tmp.name, "analysis"))
        result = server._open_control_panel(params)
        if result.get("status") == "launched" and result.get("pid"):
            self.addCleanup(_stop_pid, result["pid"])
        return result


class LaunchWhileGateHeld(_Sandbox):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(server, "_port_owner_pid", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_panel_serves_while_this_process_holds_the_gate(self) -> None:
        # Default project arguments: the panel reads the current Resolve project.
        started = time.monotonic()
        with resolve_gate.hold("test.parent"):
            result = self._launch()
            self.assertTrue(result.get("success"), result)
            self.assertEqual(result["status"], "launched")
            with socket.create_connection(("127.0.0.1", self.port), timeout=2):
                pass
        # Waiting for the gate would take 30 s. Starting a process on a busy machine can take over 10.
        self.assertLess(time.monotonic() - started, 20)

    def test_recorded_identity_matches_the_child(self) -> None:
        result = self._launch()
        self.assertTrue(result.get("success"), result)
        with open(self.pidfile, encoding="utf-8") as fh:
            state = json.load(fh)
        live = proc_utils.process_identity(result["pid"])
        self.assertIsNotNone(live)
        self.assertEqual(state["pid"], result["pid"])
        self.assertEqual(state["port"], self.port)
        self.assertEqual(state["process_start"], live["start"])
        self.assertEqual(state["process_command"], live["command"])
        self.assertEqual(state["token_id"], server._control_panel_token_id(state["token"]))
        self.assertNotIn(state["token"], state["token_id"])


    def test_the_log_holds_no_token_and_is_private(self) -> None:
        result = self._launch()
        self.assertTrue(result.get("success"), result)
        with open(self.pidfile, encoding="utf-8") as fh:
            token = json.load(fh)["token"]
        with open(result["log_path"], encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn(f":{self.port}/", log)
        self.assertNotIn(token, log)
        if os.name != "nt":
            self.assertEqual(os.stat(result["log_path"]).st_mode & 0o777, 0o600)


class TheTokenGoesOnlyToOurPanel(_Sandbox):
    def test_a_program_that_takes_the_port_during_launch_is_not_called_the_panel(self) -> None:
        # It answers just like a panel, but cannot know this launch's token.
        from tests.test_control_panel_auth import _PanelServer
        impostor = _PanelServer(token="someone-else")
        self.addCleanup(impostor.close)
        self.port = impostor.port
        with mock.patch.object(server, "_port_owner_pid", return_value=None), \
                mock.patch.object(server, "_port_accepts_connections", return_value=False):
            result = self._launch()
        self.assertFalse(result.get("success"), result)
        self.assertNotIn("#token=", json.dumps(result).replace("#token=[hidden]", ""))
        self.assertFalse(os.path.exists(self.pidfile))

    def test_status_gives_the_link_only_for_the_process_we_started(self) -> None:
        listener = _start_listener(self, self.port)
        self._record(listener.pid, process_start="Thu Jan  1 00:00:00 1970")
        status = server._control_panel_status()
        self.assertFalse(status["running"])
        self.assertNotIn("tok-recorded", json.dumps(status))

        self._record(listener.pid)
        status = server._control_panel_status()
        self.assertTrue(status["running"])
        self.assertIn("#token=tok-recorded", status["url"])


class LifecycleActionsSkipTheGate(unittest.TestCase):
    """The launcher waits on the panel; it must not hold the Resolve gate meanwhile."""

    def _held_during(self, action: str) -> bool:
        seen = {}

        def body(**kwargs):
            seen["held"] = resolve_gate.held_by_current_thread()
            return {"success": True}

        tool = type("T", (), {"fn": staticmethod(body), "is_async": False, "name": "resolve_control"})()
        manager = type("M", (), {"_tools": {"resolve_control": tool}})()
        fake = type("F", (), {"_tool_manager": manager})()
        server._install_threaded_tool_dispatch(fake)
        asyncio.run(tool.fn(action=action, params={}))
        return seen["held"]

    def test_panel_lifecycle_actions_run_without_the_gate(self) -> None:
        for action in ("open_control_panel", "close_control_panel", "control_panel_status"):
            with self.subTest(action=action):
                self.assertFalse(self._held_during(action))

    def test_other_actions_still_take_the_gate(self) -> None:
        for action in ("get_version", "quit", None):
            with self.subTest(action=action):
                self.assertTrue(self._held_during(action))


class PanelListensBeforeReadingResolve(unittest.TestCase):
    def test_constructor_does_not_wait_for_resolve(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_context(base_root):
            release.wait(10)
            return None

        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(dash, "_current_resolve_project_context", side_effect=slow_context):
            box = {}
            worker = threading.Thread(
                target=lambda: box.setdefault("state", dash.DashboardState("Dashboard Analysis", "dashboard", root)),
                daemon=True,
            )
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive(), "DashboardState waited on Resolve before the panel could listen")
            self.assertTrue(box["state"].loading)
            release.set()

    def test_context_fills_in_when_it_arrives(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            context = dash._context_payload(
                "Live Project", "live-1",
                dash.project_root_for_dashboard(project_name="Live Project", project_id="live-1", analysis_root=root),
                source="resolve")
            with mock.patch.object(dash, "_current_resolve_project_context", return_value=context):
                state = dash.DashboardState("Dashboard Analysis", "dashboard", root)
                state.load_resolve_context()
            self.assertFalse(state.loading)
            self.assertEqual(state.project_name, "Live Project")
            self.assertEqual(state.project_id, "live-1")
            self.assertTrue(state.project_root.endswith(os.path.basename(context["project_root"])))

    def test_resolve_busy_keeps_the_default_context(self) -> None:
        busy = resolve_gate.ResolveGateBusy("control_panel", 30.0, {"label": "render.start", "pid": 1})
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(dash, "_current_resolve_project_context", side_effect=busy):
            state = dash.DashboardState("Dashboard Analysis", "dashboard", root)
            default_root = state.project_root
            state.load_resolve_context()
        self.assertFalse(state.loading)
        self.assertEqual(state.project_name, "Dashboard Analysis")
        self.assertEqual(state.project_root, default_root)

    def test_explicit_project_is_ready_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(dash, "_current_resolve_project_context") as read:
            state = dash.DashboardState("Named", "named-1", root)
            state.load_resolve_context()
        read.assert_not_called()
        self.assertFalse(state.loading)


class LoadingRoutesAnswer(unittest.TestCase):
    """While project details load, /api routes answer "still loading" instead of hanging."""

    def setUp(self) -> None:
        from tests.test_control_panel_auth import _PanelServer
        self.panel = _PanelServer()
        self.addCleanup(self.panel.close)
        self.auth = {"Authorization": f"Bearer {self.panel.token}"}

    def test_boot_says_loading(self) -> None:
        dash.Handler.state.loading = True
        status, _, payload = self.panel.request("GET", "/api/boot", headers=self.auth)
        self.assertEqual(status, 503)
        self.assertTrue(payload["loading"])
        self.assertEqual(payload["panel"], "davinci-resolve-mcp")
        self.assertIn("loading", payload["error"].lower())

    def test_other_routes_say_loading(self) -> None:
        dash.Handler.state.loading = True
        status, _, payload = self.panel.request("GET", "/api/projects", headers=self.auth)
        self.assertEqual(status, 503)
        self.assertTrue(payload["loading"])

    def test_token_still_required_while_loading(self) -> None:
        dash.Handler.state.loading = True
        status, _, _ = self.panel.request("GET", "/api/projects")
        self.assertEqual(status, 401)

    def test_routes_answer_once_loaded(self) -> None:
        dash.Handler.state.loading = False
        status, _, payload = self.panel.request("GET", "/api/projects", headers=self.auth)
        self.assertEqual(status, 200, payload)

    def test_probe_recognises_a_loading_panel(self) -> None:
        dash.Handler.state.loading = True
        probe = server._control_panel_probe("127.0.0.1", self.panel.port)
        self.assertTrue(probe["is_dashboard"])

    def test_page_retries_boot_and_writes_status_as_text(self) -> None:
        self.assertIn("payload.loading", dash.HTML)
        self.assertIn("loadingBanner.textContent", dash.HTML)


class ForceRestartNeverEndsAStranger(_Sandbox):
    def test_a_program_we_did_not_start_survives_force_restart(self) -> None:
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        result = self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 1.0), "force_restart ended a program it did not start")
        self.assertFalse(result.get("success"), result)
        msg = _message(result)
        self.assertIn(str(self.port), msg)
        self.assertIn("did not start", msg)
        self.assertRegex(msg, r"port=\d+")

    def test_reused_pid_survives_force_restart(self) -> None:
        # The record names this pid, but the process with it now started at another time.
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        self._record(listener.pid, process_start="Thu Jan  1 00:00:00 1970")
        result = self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 1.0), "force_restart ended a process whose pid was reused")
        self.assertFalse(result.get("success"), result)

    def test_changed_command_line_survives_force_restart(self) -> None:
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        self._record(listener.pid, process_command="python -m something.else")
        self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 1.0))

    def test_record_for_another_port_does_not_count(self) -> None:
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        self._record(listener.pid, port=self.port + 1)
        self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 1.0))

    def test_record_with_a_tampered_token_id_does_not_count(self) -> None:
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        self._record(listener.pid, token_id="0000000000000000")
        self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 1.0))

    def test_stranger_error_does_not_suggest_force_restart(self) -> None:
        listener = _start_listener(self, self.port)
        self._own_port(listener)
        result = self._launch()
        msg = _message(result)
        self.assertNotIn("force_restart=true to terminate", msg)
        self.assertIn("did not start", msg)
        self.assertIsNone(listener.poll())

    def test_our_stale_panel_is_replaced(self) -> None:
        # Control: the process recorded at launch (pid, start time, command line,
        # port, token id all matching) is ended and a fresh panel takes the port.
        ours = _start_listener(self, self.port)
        self._own_port(ours)
        self._record(ours.pid)
        result = self._launch(force_restart=True)
        self.assertTrue(_wait_exit(ours, 5.0), "our own stale panel was not ended")
        self.assertTrue(result.get("success"), result)
        self.assertEqual(result["status"], "launched")
        self.assertNotEqual(result["pid"], ours.pid)

    def test_our_stale_panel_is_reported_without_force_restart(self) -> None:
        ours = _start_listener(self, self.port)
        self._own_port(ours)
        self._record(ours.pid)
        with mock.patch.object(server, "_control_panel_probe",
                               return_value={"is_dashboard": True, "version": "0.0.1"}):
            result = self._launch()
        self.assertEqual(result.get("status"), "stale_running", result)
        self.assertIn("force_restart=true", result["remediation"])
        self.assertIsNone(ours.poll())


class UnknownPortOwner(_Sandbox):
    """No lsof (Windows) or a wedged one: the port's owner cannot be looked up."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(server, "_port_owner_pid", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_stranger_is_refused_and_survives(self) -> None:
        listener = _start_listener(self, self.port)
        for params in ({}, {"force_restart": True}):
            with self.subTest(**params):
                result = self._launch(**params)
                self.assertFalse(result.get("success"), result)
                self.assertEqual(result["error"]["code"], "PORT_IN_USE")
                self.assertFalse(_wait_exit(listener, 0.5))

    def test_a_reused_pid_survives(self) -> None:
        listener = _start_listener(self, self.port)
        self._record(listener.pid, process_start="Thu Jan  1 00:00:00 1970")
        result = self._launch(force_restart=True)
        self.assertFalse(_wait_exit(listener, 0.5))
        self.assertFalse(result.get("success"), result)

    def test_our_recorded_panel_is_still_replaced(self) -> None:
        ours = _start_listener(self, self.port)
        self._record(ours.pid)
        result = self._launch(force_restart=True)
        self.assertTrue(_wait_exit(ours, 5.0), "our own panel was not ended")
        self.assertEqual(result.get("status"), "launched", result)


class SlowStart(_Sandbox):
    """A busy computer: the panel runs, and answers late or never."""

    def test_a_panel_that_answers_after_five_seconds_is_not_ended(self) -> None:
        real, first = server._control_panel_reported_token_id, []

        def late(*args):
            first.append(time.monotonic())
            return real(*args) if first[-1] - first[0] > 5 else None

        with mock.patch.object(server, "_control_panel_reported_token_id", side_effect=late):
            result = self._launch()
        self.assertEqual(result.get("status"), "launched", result)

    def test_a_panel_that_never_answers_is_ended_and_said_so(self) -> None:
        started, real = [], subprocess.Popen

        def popen(*args, **kwargs):
            child = real(*args, **kwargs)
            started.append(child)
            return child

        with mock.patch.object(server, "_control_panel_reported_token_id", return_value=None), \
                mock.patch.object(server, "_CONTROL_PANEL_START_SECONDS", 0.5), \
                mock.patch.object(server.subprocess, "Popen", side_effect=popen):
            result = self._launch()
        self.assertIn("did not start answering", result["error"]["message"])
        panel = [child for child in started if str(child.pid) in result["error"]["message"]]
        self.assertEqual(len(panel), 1)
        self.assertTrue(_wait_exit(panel[0], 10.0), "the panel that never answered was left running")


class CloseOnlyEndsOurPanel(_Sandbox):
    def test_close_leaves_a_reused_pid_alone(self) -> None:
        listener = _start_listener(self, self.port)
        self._record(listener.pid, process_start="Thu Jan  1 00:00:00 1970")
        result = server._close_control_panel()
        self.assertFalse(_wait_exit(listener, 1.0), "close_control_panel ended a process it did not start")
        self.assertFalse(result.get("was_running"), result)
        self.assertFalse(os.path.exists(self.pidfile))

    def test_close_ends_our_panel(self) -> None:
        ours = _start_listener(self, self.port)
        self._record(ours.pid)
        result = server._close_control_panel()
        self.assertTrue(_wait_exit(ours, 5.0))
        self.assertTrue(result.get("was_running"), result)


class TransportStopOnlyEndsOurServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "transport.json")
        patcher = mock.patch("src.utils.mcp_transport.TRANSPORT_STATE_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, pid: int, **overrides) -> None:
        identity = proc_utils.process_identity(pid) or {}
        state = {"transport": "streamable-http", "host": "127.0.0.1", "port": 1, "token": "t",
                 "pid": pid, "process_start": identity.get("start"),
                 "process_command": identity.get("command")}
        state.update(overrides)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    def test_stop_leaves_a_reused_pid_alone(self) -> None:
        listener = _start_listener(self, _free_port())
        self._write(listener.pid, process_start="Thu Jan  1 00:00:00 1970")
        result = dash._transport_stop()
        self.assertFalse(_wait_exit(listener, 1.0), "transport stop ended a process it did not start")
        self.assertFalse(result.get("success"), result)

    def test_stop_leaves_a_record_without_identity_alone(self) -> None:
        listener = _start_listener(self, _free_port())
        self._write(listener.pid, process_start=None, process_command=None)
        dash._transport_stop()
        self.assertFalse(_wait_exit(listener, 1.0))

    def test_stop_ends_our_server(self) -> None:
        ours = _start_listener(self, _free_port())
        self._write(ours.pid)
        result = dash._transport_stop()
        self.assertTrue(_wait_exit(ours, 5.0))
        self.assertTrue(result.get("success"), result)

    def test_written_state_records_this_process(self) -> None:
        from src.utils import mcp_transport
        mcp_transport.write_transport_state("streamable-http", "127.0.0.1", 1, "t")
        with open(self.path, encoding="utf-8") as fh:
            state = json.load(fh)
        live = proc_utils.process_identity(os.getpid())
        self.assertEqual(state["process_start"], live["start"])
        self.assertEqual(state["process_command"], live["command"])


class ProcessIdentity(unittest.TestCase):
    def test_reads_this_process(self) -> None:
        identity = proc_utils.process_identity(os.getpid())
        self.assertIsNotNone(identity)
        self.assertTrue(identity["start"])
        self.assertTrue(identity["command"])

    def test_unknown_pid_has_none(self) -> None:
        self.assertIsNone(proc_utils.process_identity(-1))
        self.assertIsNone(proc_utils.process_identity(0))

    def test_terminate_requires_both_values(self) -> None:
        with mock.patch.object(proc_utils.os, "kill") as kill:
            for start, command in ((None, "x"), ("x", None), ("", "")):
                self.assertEqual(proc_utils.terminate_recorded_process(12345, start, command), "not_ours")
        kill.assert_not_called()

    def test_windows_identity_comes_from_the_process_handle(self) -> None:
        # Windows cannot run here; the branch is exercised against a fake kernel32.
        calls = []

        class FakeKernel32:
            class _Fn:
                def __init__(self, impl):
                    self.impl = impl

                def __call__(self, *args):
                    return self.impl(*args)

            def __init__(self):
                self.OpenProcess = self._Fn(lambda access, inherit, pid: calls.append(("open", pid)) or 7)
                self.CloseHandle = self._Fn(lambda handle: calls.append(("close", handle)) or 1)

                def times(handle, created, exited, kernel, user):
                    created._obj.dwLowDateTime = 5
                    created._obj.dwHighDateTime = 1
                    return 1

                def image(handle, flags, buf, size):
                    buf.value = "C:\\Python\\python.exe"
                    return 1

                self.GetProcessTimes = self._Fn(times)
                self.QueryFullProcessImageNameW = self._Fn(image)

        import ctypes
        with mock.patch.object(ctypes, "WinDLL", create=True, return_value=FakeKernel32()):
            identity = proc_utils._windows_process_identity(4242)
        self.assertEqual(identity, {"start": str((1 << 32) | 5), "command": "C:\\Python\\python.exe"})
        self.assertEqual(calls, [("open", 4242), ("close", 7)])


class NoUnverifiedSignalsGuard(unittest.TestCase):
    """Every signal sent to a pid goes through terminate_recorded_process.

    The exceptions end processes the code started itself in the same run and
    still holds a handle or pid set for. A new call site must either use the
    helper or be added here with that reason.
    """

    ALLOWED = {
        ("src/utils/proc.py", "terminate_recorded_process"),
        # Resolve instances this run launched, tracked by pid set since launch.
        ("src/utils/launched_resolve.py", "stop"),
        # The process tree of a child Popen this run started.
        ("src/utils/bounded_work.py", "kill_process_tree"),
    }

    def test_no_new_signal_sites(self) -> None:
        offenders = []
        for path in sorted((REPO / "src").rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for func in ast.walk(tree):
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(func):
                    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr in {"kill", "killpg"}
                            and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"):
                        continue
                    sig = node.args[1] if len(node.args) > 1 else None
                    if isinstance(sig, ast.Constant) and sig.value == 0:
                        continue  # liveness probe
                    if (rel, func.name) not in self.ALLOWED:
                        offenders.append(f"{rel}:{node.lineno} in {func.name}()")
        self.assertEqual(sorted(set(offenders)), [], "signal sent without checking the recorded process identity")

    def test_allowlist_entries_still_exist(self) -> None:
        for rel, name in self.ALLOWED:
            source = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn(f"def {name}(", source, f"{rel} no longer defines {name}")


if __name__ == "__main__":
    unittest.main()
