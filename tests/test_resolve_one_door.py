"""Everything that calls Resolve goes through the gate, off the event loop.

Background jobs ran beside other calls, resources called Resolve on the event
loop (and could launch it), the async tool's state hook ran outside the gate,
and parts of the control panel and the command line took no lock at all.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import ExitStack
from unittest import mock

from src import analysis_dashboard as dash
from src import server
from src.granular import common
from src.granular import mcp as granular_mcp
from src.utils import background_jobs, page_lock, resolve_gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANG = 20


class WatchedResolve:
    """Every call records its thread, whether the gate was held, and any overlap."""

    VALUES = {"GetName": "Show", "GetUniqueId": "id-1", "GetVersionString": "21.2.1.7",
              "GetVersion": [21, 2, 1, 7, ""], "GetProductName": "DaVinci Resolve Studio",
              "GetStartFrame": 0, "GetEndFrame": 100, "GetTrackCount": 1, "GetCurrentPage": "edit",
              "GetTimelineCount": 1, "GetStartTimecode": "01:00:00:00"}

    def __init__(self, seconds=0.0):
        self.seconds, self.calls, self.inside, self.overlaps, self.ungated = seconds, [], 0, 0, []
        self._lock = threading.Lock()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*_args):
            with self._lock:
                self.inside += 1
                self.overlaps += self.inside > 1
                self.calls.append((name, threading.get_ident()))
                if not resolve_gate.held_by_current_thread():
                    self.ungated.append(name)
            time.sleep(self.seconds)
            with self._lock:
                self.inside -= 1
            return self.VALUES.get(name, self)
        return call


class _Base(unittest.TestCase):
    limit = "15"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="one_door_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.enter(mock.patch.dict(os.environ, {
            "RESOLVE_MCP_GATE_LOCK": os.path.join(self.tmp, "gate.lock"),
            "RESOLVE_MCP_GATE_TIMEOUT": self.limit}))
        self.enter(mock.patch.object(page_lock, "_LOCKFILE", os.path.join(self.tmp, "page.lock")))

    def enter(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def connected(self, fake):
        for owner in (server, common):
            self.enter(mock.patch.object(owner, "resolve", fake))
            self.enter(mock.patch.object(owner, "_try_connect", lambda: fake))
            self.enter(mock.patch.object(owner, "get_resolve", lambda: fake))
        return fake

    def park(self, label="timeline.export"):
        inside, done = threading.Event(), threading.Event()

        def run():
            with resolve_gate.hold(label):
                inside.set()
                done.wait(HANG * 3)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(inside.wait(HANG))

        def release():
            done.set()
            thread.join(HANG)
        self.addCleanup(release)
        return release


class BackgroundJobTest(_Base):
    def ended(self, job_id):
        deadline = time.monotonic() + HANG
        while time.monotonic() < deadline:
            job = background_jobs.job_status(job_id)
            if job["status"] != "running":
                return job
            time.sleep(0.02)
        self.fail("the job never ended")

    def test_two_jobs_and_a_foreground_call_never_overlap(self):
        fake = self.connected(WatchedResolve(seconds=0.1))

        def work():
            for _ in range(3):
                fake.ImportTimelineFromFile("x")
            return {"success": True}
        jobs = [background_jobs.start_job(f"job.{n}", work) for n in range(2)]
        result = asyncio.run(self._dispatched("resolve_control")(action="get_page"))
        self.assertEqual(result["page"], "edit")
        self.assertEqual([self.ended(job)["status"] for job in jobs], ["done", "done"])
        self.assertEqual([name for name, _ in fake.calls].count("ImportTimelineFromFile"), 6)
        self.assertEqual((fake.overlaps, fake.ungated), (0, []))

    def _dispatched(self, name):
        tool = type("T", (), {"fn": staticmethod(getattr(server, name)), "is_async": False, "name": name})()
        app = type("F", (), {})()
        app._tool_manager = type("M", (), {"_tools": {name: tool}})()
        server._install_threaded_tool_dispatch(app)
        return tool.fn

    def test_control_the_gate_is_free_between_the_steps_of_a_followed_job(self):
        """Resolve may work on one for an hour; only starting and asking take a turn."""
        fake = self.connected(WatchedResolve())
        state = ["Analyzing"]

        def follow(result):
            fake.GetTranscribeAudioStatus()
            return state[0] == "Complete", result, state[0]
        job_id = background_jobs.start_job("folder.transcribe_audio", lambda: {"success": True}, follow=follow)
        deadline = time.monotonic() + HANG
        while not background_jobs._jobs[job_id]["following"] and time.monotonic() < deadline:
            time.sleep(0.01)
        with resolve_gate.hold("another call", timeout=1):
            self.assertIsNone(resolve_gate.current_long_op())
        self.assertEqual(background_jobs.job_status(job_id)["status"], "running")
        state[0] = "Complete"
        self.assertEqual(background_jobs.job_status(job_id)["status"], "done")
        self.assertEqual(fake.ungated, [])

    def test_a_job_that_cannot_get_a_turn_ends_without_running(self):
        self.park()
        ran = []
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.3"}):
            job = self.ended(background_jobs.start_job("media_pool.import_timeline", lambda: ran.append(1)))
        self.assertEqual((job["status"], ran), ("error", []))
        self.assertIn("timeline.export", job["error"])


class AsyncToolTest(_Base):
    def test_the_state_hook_of_the_async_tool_runs_gated_and_off_the_loop(self):
        fake = self.connected(WatchedResolve())
        loop_thread = []

        async def run():
            loop_thread.append(threading.get_ident())
            return await server.media_analysis("summarize", {})
        with mock.patch.object(server, "_check", return_value=(None, None, server._err("stop here"))):
            result = asyncio.run(run())
        self.assertEqual(result["error"]["message"], "stop here")
        self.assertIn("lifecycle", result["_operation"])
        self.assertIn("GetEndFrame", [name for name, _ in fake.calls], "the hook no longer reads the state")
        self.assertEqual(fake.ungated, [])
        self.assertNotIn(loop_thread[0], {thread for _, thread in fake.calls})

    def test_the_state_hook_never_enters_beside_another_call(self):
        """Code that calls a tool body directly, outside the dispatch, has no gate of its own."""
        fake = self.connected(WatchedResolve())
        self.assertEqual(server._get_resolve_lifecycle_state()["timeline_name"], "Show")
        self.assertEqual(fake.ungated, [])
        fake.calls.clear()
        self.park()
        self.assertIsNone(server._get_resolve_lifecycle_state())
        self.assertEqual(fake.calls, [])


def resources(app):
    manager = app._resource_manager
    return {**manager._resources, **manager._templates}


class ResourceTest(_Base):
    """Reads go through a copy of each server's registrations, wrapped as at startup."""

    def wrapped(self, app):
        entries = {uri: entry.model_copy() for uri, entry in resources(app).items()}
        copy = type("F", (), {})()
        copy._resource_manager = type("M", (), {
            "_resources": {u: e for u, e in entries.items() if u in app._resource_manager._resources},
            "_templates": {u: e for u, e in entries.items() if u in app._resource_manager._templates}})()
        self.assertEqual(server._install_threaded_resource_dispatch(copy), len(entries))
        return entries

    async def read(self, entry):
        if hasattr(entry, "uri_template"):
            result = entry.fn(**{name: "x" for name in entry.parameters["properties"]})
            return await result if asyncio.iscoroutine(result) else result
        return await entry.read()

    def test_a_resource_waits_off_the_loop_and_says_busy(self):
        self.connected(WatchedResolve())
        self.park()
        entries = self.wrapped(server.mcp)

        async def run():
            ticks = []

            async def tick():
                while True:
                    ticks.append(1)
                    await asyncio.sleep(0.02)
            ticker = asyncio.create_task(tick())
            text = await self.read(entries["status://current_project"])
            ticker.cancel()
            return json.loads(text), len(ticks)
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.5"}):
            answer, ticks = asyncio.run(run())
        self.assertEqual(answer["error"]["code"], "RESOLVE_BUSY")
        self.assertIn("timeline.export", answer["error"]["message"])
        self.assertGreater(ticks, 5, "the event loop stood still")

    def test_every_resource_of_both_servers_calls_resolve_only_through_the_gate(self):
        for app in (server.mcp, granular_mcp):
            fake = WatchedResolve()
            with ExitStack() as stack:
                for module in [m for n, m in list(sys.modules.items())
                               if n == "src.server" or n.startswith("src.granular.")]:
                    if hasattr(module, "get_resolve"):
                        stack.enter_context(mock.patch.object(module, "get_resolve", lambda: fake))
                for uri, entry in self.wrapped(app).items():
                    with self.subTest(uri=uri):
                        fake.calls.clear()

                        async def run():
                            try:
                                await asyncio.wait_for(self.read(entry), HANG)
                            except ValueError:
                                pass  # a fake value the body cannot use; the calls are what counts
                            return threading.get_ident()
                        loop_thread = asyncio.run(run())
                        self.assertEqual(fake.ungated, [])
                        self.assertNotIn(loop_thread, {thread for _, thread in fake.calls})

    def test_a_resource_never_launches_resolve(self):
        for owner, app, uri in ((server, server.mcp, "status://resolve_connection"),
                                (common, granular_mcp, "resolve://current-project")):
            with self.subTest(uri=uri), ExitStack() as stack:
                launched = []
                real = owner._get_resolve_unpatched
                for name, value in (("_launch_resolve", lambda *a, **k: launched.append(1)),
                                    ("_try_connect", lambda: None), ("resolve", None),
                                    ("resolve_is_running", lambda: False), ("get_resolve", real)):
                    stack.enter_context(mock.patch.object(owner, name, value))
                asyncio.run(self.read(self.wrapped(app)[uri]))
                self.assertEqual(launched, [])
                # Control: a tool call still launches a Resolve that is not running.
                owner.get_resolve()
                self.assertEqual(launched, [1])

    def test_control_resources_that_need_no_resolve_answer_while_one_call_is_parked(self):
        self.connected(WatchedResolve())
        self.park()
        entries = self.wrapped(server.mcp)
        start = time.monotonic()
        answer = json.loads(asyncio.run(self.read(entries["status://mcp_version"])))
        self.assertEqual(answer["version"], server.VERSION)
        self.assertLess(time.monotonic() - start, 1.0)

    def test_both_servers_install_it_at_startup(self):
        with open(server.__file__, encoding="utf-8") as handle:
            source = handle.read()
        for app in ("mcp", "granular_mcp"):
            self.assertIn(f"\n    _install_threaded_tool_dispatch({app})".replace("\n    ", ""), source)
            self.assertIn(f"_install_threaded_resource_dispatch({app})", source)


class GranularStartupTest(_Base):
    def test_the_startup_connection_is_gated_and_does_not_wait(self):
        fake = WatchedResolve()
        self.enter(mock.patch.object(common, "dvr_script", object()))
        self.enter(mock.patch.object(common, "resolve", None))
        self.enter(mock.patch.object(common, "connect_resolve", lambda _: fake))
        self.assertIs(common.connect_at_startup(), fake)
        self.assertEqual(fake.ungated, [])
        fake.calls.clear()
        self.park()
        start = time.monotonic()
        common.connect_at_startup()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(fake.calls, [])


class PanelTest(_Base):
    def test_the_identity_probe_is_gated(self):
        fake = WatchedResolve()
        with mock.patch.object(dash, "connect_resolve", return_value=fake), \
                mock.patch.object(dash, "setup_environment"):
            self.assertTrue(dash._resolve_identity()["available"])
        self.assertEqual(fake.ungated, [])

    def test_a_busy_resolve_is_503_with_the_reason(self):
        from tests.test_control_panel_auth import _PanelServer

        panel = _PanelServer()
        self.addCleanup(panel.close)
        auth = {"Authorization": f"Bearer {panel.token}", "Content-Type": "application/json"}
        self.park()
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.2"}):
            for method, path, body in (
                ("GET", "/api/boot", None),
                ("GET", "/api/projects/all", None),
                ("GET", "/api/resolve/media", None),
                ("POST", "/api/resolve/open_clip", {"clip_id": "c"}),
                ("POST", "/api/timeline_versions/action", {"action": "archive"}),
                ("POST", "/api/resolve_ai/run", {"op": "transcribe_audio"}),
            ):
                with self.subTest(path=path):
                    status, _, payload = panel.request(
                        method, path, headers=auth, body=json.dumps(body) if body else None)
                    self.assertEqual(status, 503)
                    self.assertIsInstance(payload["error"], str)
                    self.assertIn("timeline.export", payload["error"])
                    self.assertEqual(payload["code"], "RESOLVE_BUSY")
            # Control: a route that needs no Resolve is not held up by it.
            for path in ("/api/setup/defaults", "/api/caps", "/api/resolve_ai/governance"):
                with self.subTest(path=path):
                    status, _, payload = panel.request("GET", path, headers=auth)
                    self.assertEqual((status, payload["success"]), (200, True))


class CommandLineTest(_Base):
    def test_a_command_takes_the_gate(self):
        from src import cli

        fake = self.connected(WatchedResolve())
        spec = cli.build_registry()["resolve_control"]
        self.assertEqual(cli._invoke_tool(spec, "get_page", {})["page"], "edit")
        self.assertEqual(fake.ungated, [])
        self.park()
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.2"}):
            self.assertEqual(cli._invoke_tool(spec, "get_page", {})["error"]["code"], "RESOLVE_BUSY")
            self.assertIn("jobs", cli._invoke_tool(spec, "list_jobs", {}))


class PageLockLimitTest(_Base):
    limit = "0.5"

    def refused(self):
        out = []

        def run():
            try:
                with page_lock.page_lock():
                    out.append("entered")
            except resolve_gate.ResolveGateBusy as exc:
                out.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(HANG)
        self.assertFalse(thread.is_alive(), "the page lock was waited for without a limit")
        return out[0]

    def test_another_thread_holding_the_page_is_a_bounded_wait(self):
        with page_lock.page_lock():
            answer = self.refused()
        self.assertIsInstance(answer, resolve_gate.ResolveGateBusy)
        self.assertIn("page", str(answer))
        self.assertEqual(self.refused(), "entered")  # Control: free again.
        self.assertEqual(page_lock._depth, 0)

    def test_another_process_holding_the_page_is_a_bounded_wait(self):
        code = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {REPO!r})
            from src.utils import page_lock
            page_lock._LOCKFILE = {page_lock._LOCKFILE!r}
            with page_lock.page_lock():
                print("held", flush=True)
                sys.stdin.read()
        """)
        child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "held")
            self.assertIsInstance(self.refused(), resolve_gate.ResolveGateBusy)
            self.assertEqual(page_lock._depth, 0)
        finally:
            child.stdin.close()
            child.wait(HANG)
            child.stdout.close()
        self.assertEqual(self.refused(), "entered")

    def test_putting_the_page_back_reports_a_busy_page_instead_of_raising(self):
        out = []
        with page_lock.page_lock():
            thread = threading.Thread(
                target=lambda: out.append(page_lock.restore_page(mock.Mock(), "edit", what="a test")), daemon=True)
            thread.start()
            thread.join(HANG)
        self.assertFalse(out[0]["restored"])
        self.assertIn("page", out[0]["error"])

    def test_the_tool_answers_busy_and_says_the_page_was_not_switched(self):
        fake = self.connected(WatchedResolve())
        out = []
        with page_lock.page_lock():
            thread = threading.Thread(target=lambda: out.append(server._call_under_gate(
                "resolve_control.open_page", lambda: server.resolve_control("open_page", {"page": "color"}))), daemon=True)
            thread.start()
            thread.join(HANG)
        self.assertEqual(out[0]["error"]["code"], "RESOLVE_BUSY")
        self.assertIn("page", out[0]["error"]["message"])
        self.assertNotIn("OpenPage", [name for name, _ in fake.calls])


#: Where code leaves the thread it was called on, and why that stays behind the door.
THREAD_SITES = {
    "src/utils/mix_plan.py:__init__": "the timer that ends a stuck ffmpeg",
    "src/server.py:_run_gated_off_loop": "takes the gate in the worker thread",
    "src/server.py:_run_coroutine_here": "the calling thread holds the gate and waits for it",
    "src/server.py:run_off_thread": "takes the gate in the worker thread",
    "src/utils/background_jobs.py:start_job": "_run takes the gate",
    "src/utils/background_jobs.py:_refresh": "the question takes the gate",
    "src/utils/media_analysis_jobs.py:start_batch_job_runner": "ffmpeg and transcription on files, no Resolve",
    "src/utils/media_analysis.py:execute_plan": "ffmpeg and transcription on files, no Resolve",
    "src/utils/analysis_caps.py:run_with_timeout": "analysis on files, no Resolve",
    "src/utils/running_servers.py:start": "reads the process table, no Resolve",
    "src/utils/update_check.py:start_background_update_check": "asks GitHub, no Resolve",
    "src/utils/resolve_bridge.py:start": "runs inside Resolve itself",
    "src/utils/resolve_isolated.py:ready": "reads one line from the child process; the caller holds the gate and waits",
    "src/utils/resolve_isolated_child.py:start": "the child serves calls whose sender holds the gate",
    "src/utils/resolve_isolated_child.py:main": "waits for the server to go, no Resolve",
    "src/utils/resolve_observer.py:_ask_disk": "stats a disk that may never answer, no Resolve",
    "src/analysis_dashboard.py:_probe_paths_exist": "stats files, no Resolve",
    "src/analysis_dashboard.py:main": "reads the project through the gated panel functions",
}
_SPAWNERS = {"Thread", "run_sync", "run_in_executor", "to_thread", "ThreadPoolExecutor", "Timer", "create_task"}


def thread_sites(source):
    """Innermost function names that start work on another thread."""
    found = set()

    def visit(node, name):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        if isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if called in _SPAWNERS:
                found.add(name)
        for child in ast.iter_child_nodes(node):
            visit(child, name)
    visit(ast.parse(source), "<module>")
    return found


def ungated_panel_functions(source):
    """Panel functions that reach Resolve with neither a gate of their own nor only gated callers."""
    tree = ast.parse(source)
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    calls, touches, gated = {}, set(), set()
    for name, node in functions.items():
        calls[name] = {c.func.id for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        if {"_safe_call", "_connect_resolve_read_only", "connect_resolve"} & calls[name]:
            touches.add(name)
        decorators = " ".join(ast.unparse(d) for d in node.decorator_list)
        if "_serialize_resolve" in decorators or "_gated_tool_proxy" in decorators:
            gated.add(name)
    offenders = set()
    for name in touches - gated:
        pending, seen = [name], set()
        while pending:
            current = pending.pop()
            if current in seen or current in gated:
                continue
            seen.add(current)
            if "_RESOLVE_API_LOCK" in ast.unparse(functions[current]):
                continue
            callers = [other for other in functions if current in calls[other] and other != current]
            if not callers:
                offenders.add(name)
            pending += callers
    return offenders


#: The files that may connect to Resolve. The tools and resources of both servers are
#: gated where they are dispatched; the others take the gate themselves.
CONNECTORS = {
    "src/server.py", "src/granular", "src/cli.py", "src/batch_cli.py", "src/analysis_dashboard.py",
    "src/utils/resolve_connection.py", "src/utils/resolve_acquire.py",
}
_CONNECT = {"get_resolve", "_try_connect", "connect_resolve", "scriptapp"}


def connects(source):
    return any(isinstance(node, ast.Call) and (
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) in _CONNECT
        for node in ast.walk(ast.parse(source)))


class SourceGuardTest(unittest.TestCase):
    def test_only_the_known_files_connect_to_resolve(self):
        found = set()
        for folder, _, names in os.walk(os.path.join(REPO, "src")):
            for name in names:
                # The *_live_probe files are scripts a developer runs by hand.
                if name.endswith(".py") and not name.endswith("_live_probe.py"):
                    path = os.path.join(folder, name)
                    with open(path, encoding="utf-8") as handle:
                        if connects(handle.read()):
                            relative = os.path.relpath(path, REPO).replace(os.sep, "/")
                            found.add("src/granular" if relative.startswith("src/granular/") else relative)
        self.assertEqual(found, CONNECTORS, "take the Resolve gate there, then list the file here")

    def test_every_place_that_starts_a_thread_is_known(self):
        found = set()
        for folder, _, names in os.walk(os.path.join(REPO, "src")):
            for name in names:
                if name.endswith(".py"):
                    path = os.path.join(folder, name)
                    with open(path, encoding="utf-8") as handle:
                        relative = os.path.relpath(path, REPO).replace(os.sep, "/")
                        found |= {f"{relative}:{site}" for site in thread_sites(handle.read())}
        self.assertEqual(found, set(THREAD_SITES),
                         "a thread does not inherit the gate: take it there, then list the place here with the reason")

    def test_the_panel_reaches_resolve_only_behind_the_gate(self):
        with open(dash.__file__, encoding="utf-8") as handle:
            self.assertEqual(ungated_panel_functions(handle.read()), set())

    def test_the_guards_see_an_offender(self):
        self.assertTrue(connects("def f():\n    return server.get_resolve()"))
        self.assertFalse(connects("def f():\n    'get_resolve()'"))
        self.assertEqual(thread_sites("def f():\n    threading.Thread(target=g).start()"), {"f"})
        bare = "def route():\n    probe()\ndef probe():\n    _safe_call(r, 'GetName')\n"
        self.assertEqual(ungated_panel_functions(bare), {"probe"})
        self.assertEqual(ungated_panel_functions("@_serialize_resolve\n" + bare), set())


if __name__ == "__main__":
    unittest.main()
