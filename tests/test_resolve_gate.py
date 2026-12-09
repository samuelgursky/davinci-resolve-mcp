"""One gate in front of the Resolve scripting bridge: threads, the async tool, the panel, processes.

Before: sync tools serialised on a per-process lock, the async media_analysis
tool took no lock at all, and the control panel (a separate process) held a
lock of its own. A media_analysis branch and a sync tool could be inside the
bridge together, and the panel and a server could always be.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from src import server
from src.utils import resolve_gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Async tools that take the gate in their own wrapper. Any other async tool would
# skip the threaded dispatch, and with it the gate.
GATED_ASYNC_TOOLS = {"media_analysis"}


class FakeTool:
    def __init__(self, fn, name="t"):
        self.fn = fn
        self.is_async = False
        self.name = name


class FakeMCP:
    def __init__(self, tools):
        self._tool_manager = type("M", (), {})()
        self._tool_manager._tools = tools


class FakeResolve:
    """Records any call that enters while another is inside."""

    def __init__(self):
        self.inside = 0
        self.reentries = 0
        self.calls = 0
        self._lock = threading.Lock()

    def enter(self, seconds=0.3):
        with self._lock:
            self.inside += 1
            self.calls += 1
            if self.inside > 1:
                self.reentries += 1
        time.sleep(seconds)
        with self._lock:
            self.inside -= 1


def _hold_in_child(label: str, seconds: float) -> subprocess.Popen:
    """Start a second interpreter that holds the gate; returns once it holds it."""
    code = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {REPO!r})
        from src.utils import resolve_gate
        with resolve_gate.hold({label!r}):
            print("held", flush=True)
            time.sleep({seconds})
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=dict(os.environ))
    line = proc.stdout.readline().strip()
    if line != "held":
        proc.kill()
        raise AssertionError(f"child never took the gate: {line!r} {proc.stderr.read()}")
    return proc


def _try_in_child(timeout: float) -> str:
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {REPO!r})
        from src.utils import resolve_gate
        try:
            with resolve_gate.hold("probe", timeout={timeout}):
                print("got")
        except resolve_gate.ResolveGateBusy:
            print("busy")
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=dict(os.environ), timeout=60)
    return out.stdout.strip() or out.stderr.strip()


class GateTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="resolve_gate_")
        env = mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_LOCK": os.path.join(self.tmp, "gate.lock")})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)


class InProcessTest(GateTestBase):
    def test_reentrant_in_one_thread(self):
        with resolve_gate.hold("outer"):
            with resolve_gate.hold("inner"):
                self.assertTrue(resolve_gate.held_by_current_thread())
            self.assertTrue(resolve_gate.held_by_current_thread())
        self.assertFalse(resolve_gate.held_by_current_thread())

    def test_another_thread_waits_for_release(self):
        order = []
        entered = threading.Event()

        def other():
            entered.set()
            with resolve_gate.hold("other"):
                order.append("other")

        with resolve_gate.hold("first"):
            t = threading.Thread(target=other)
            t.start()
            entered.wait(5)
            time.sleep(0.2)
            order.append("first")
        t.join(10)
        self.assertEqual(order, ["first", "other"])


class CrossProcessTest(GateTestBase):
    def test_second_interpreter_times_out_naming_the_holder(self):
        child = _hold_in_child("child.long_op", 3)
        try:
            start = time.monotonic()
            with self.assertRaises(resolve_gate.ResolveGateBusy) as caught:
                with resolve_gate.hold("parent", timeout=0.4):
                    pass
            self.assertGreaterEqual(time.monotonic() - start, 0.35)
            self.assertEqual((caught.exception.holder or {}).get("pid"), child.pid)
            self.assertEqual((caught.exception.holder or {}).get("label"), "child.long_op")
        finally:
            child.wait(30)
        with resolve_gate.hold("parent", timeout=5):
            pass

    def test_holding_here_blocks_another_interpreter(self):
        with resolve_gate.hold("parent"):
            self.assertEqual(_try_in_child(0.3), "busy")
        self.assertEqual(_try_in_child(5), "got")

    def test_dispatched_tool_answers_resolve_busy_when_another_process_holds(self):
        tool = FakeTool(lambda **kw: {"success": True}, name="timeline")
        server._install_threaded_tool_dispatch(FakeMCP({"timeline": tool}))
        child = _hold_in_child("render.start", 3)
        try:
            with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.3"}):
                result = asyncio.run(tool.fn(action="get_current"))
        finally:
            child.wait(30)
        blob = json.dumps(result)
        self.assertIn("RESOLVE_BUSY", blob)
        self.assertIn("render.start", blob)


class AsyncToolSharesTheGateTest(GateTestBase):
    def test_sync_tool_and_media_analysis_never_enter_resolve_together(self):
        fake = FakeResolve()

        def sync_body(**kw):
            fake.enter()
            return {"success": True}

        def fake_check():
            fake.enter()
            return None, None, {"success": False, "error": "stop here"}

        tool = FakeTool(sync_body, name="timeline")
        server._install_threaded_tool_dispatch(FakeMCP({"timeline": tool}))

        async def both():
            first = asyncio.create_task(tool.fn(action="get_current"))
            await asyncio.sleep(0.1)  # the sync tool is now inside Resolve
            await server.media_analysis("summarize", {})
            await first

        with mock.patch.object(server, "_check", fake_check):
            asyncio.run(both())
        self.assertEqual(fake.calls, 2)
        self.assertEqual(fake.reentries, 0)

    def test_event_loop_keeps_running_while_media_analysis_works(self):
        fake = FakeResolve()

        def fake_check():
            fake.enter(0.5)
            return None, None, {"success": False, "error": "stop here"}

        ticks = []

        async def ticker(stop):
            while not stop.is_set():
                ticks.append(time.monotonic())
                await asyncio.sleep(0.05)

        async def run():
            stop = asyncio.Event()
            task = asyncio.create_task(ticker(stop))
            await asyncio.sleep(0)
            before = len(ticks)
            await server.media_analysis("summarize", {})
            during = len(ticks) - before
            stop.set()
            await task
            return during

        with mock.patch.object(server, "_check", fake_check):
            during = asyncio.run(run())
        self.assertGreaterEqual(during, 5, "the event loop was frozen while media_analysis ran")

    def test_media_analysis_inside_a_held_gate_runs_without_deadlock(self):
        out = {}

        def fake_check():
            return None, None, {"success": False, "error": "stop here"}

        def run():
            with resolve_gate.hold("panel.outer"):
                out["result"] = asyncio.run(server.media_analysis("summarize", {}))

        with mock.patch.object(server, "_check", fake_check):
            t = threading.Thread(target=run)
            t.start()
            t.join(20)
        self.assertFalse(t.is_alive(), "media_analysis deadlocked inside a held gate")
        self.assertIn("result", out)

    def test_every_async_tool_takes_the_gate_itself(self):
        tools = server.mcp._tool_manager._tools
        async_tools = {name for name in tools
                       if inspect.iscoroutinefunction(getattr(server, name, None))}
        self.assertEqual(async_tools - GATED_ASYNC_TOOLS, set())
        for name in GATED_ASYNC_TOOLS:
            self.assertIn("_run_gated_off_loop", inspect.getsource(getattr(server, name)))


class ControlPanelTest(GateTestBase):
    def test_panel_lock_is_the_cross_process_gate(self):
        from src import analysis_dashboard

        with analysis_dashboard._RESOLVE_API_LOCK:
            self.assertTrue(resolve_gate.held_by_current_thread())
            self.assertEqual(_try_in_child(0.3), "busy")
        self.assertFalse(resolve_gate.held_by_current_thread())

    def test_panel_tool_proxy_answers_resolve_busy(self):
        from src import analysis_dashboard

        child = _hold_in_child("timeline.export", 3)
        try:
            with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.3"}):
                result = analysis_dashboard.proxy_timeline_versioning_action({"action": "list"})
        finally:
            child.wait(30)
        self.assertEqual(result.get("code"), "RESOLVE_BUSY")
        self.assertEqual(result.get("busy_with"), "timeline.export")


if __name__ == "__main__":
    unittest.main()
