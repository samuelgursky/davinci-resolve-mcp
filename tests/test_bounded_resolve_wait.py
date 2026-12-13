"""Waiting for Resolve has a limit, and one record says who is in front.

A call parked inside Resolve used to block every later call in the same process
for good: only the wait on *another process* was bounded. And a long operation
was recorded per process, so a second thread's long operation counted as a step
of the first one and ran beside it.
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
from unittest import mock

import anyio

from src import server
from src.utils import background_jobs, resolve_gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Only ever reached when something is broken: generous, so a slow machine passes.
HANG = 20


class _Base(unittest.TestCase):
    limit = "0.5"

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bounded_wait_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            "RESOLVE_MCP_GATE_LOCK": os.path.join(self.tmp, "gate.lock"),
            "RESOLVE_MCP_GATE_TIMEOUT": self.limit,
        })
        env.start()
        self.addCleanup(env.stop)

    def dispatched(self, body, name="timeline"):
        """`body` as a client reaches it: wrapped by the server's real dispatch."""
        tool = type("T", (), {})()
        tool.fn, tool.is_async, tool.name = body, False, name
        app = type("F", (), {})()
        app._tool_manager = type("M", (), {"_tools": {name: tool}})()
        self.assertEqual(server._install_threaded_tool_dispatch(app), 1)
        return tool.fn

    def parked(self, enter=None):
        """Start a call that stays inside Resolve until `release()`."""
        inside, done = threading.Event(), threading.Event()

        def body(**_kwargs):
            inside.set()
            done.wait(HANG * 3)
            return {"success": True, "who": "parked"}

        fn = self.dispatched(body)
        out = {}
        run = enter or (lambda: asyncio.run(fn(action="export")))
        thread = threading.Thread(target=lambda: out.update(run()), daemon=True)
        thread.start()
        self.assertTrue(inside.wait(HANG))

        def release():
            done.set()
            thread.join(HANG)
            return out
        self.addCleanup(release)
        return release

    def in_time(self, fn):
        """fn()'s result, or a failure when it is still waiting after HANG seconds."""
        out = {}
        thread = threading.Thread(target=lambda: out.setdefault("value", fn()), daemon=True)
        thread.start()
        thread.join(HANG)
        self.assertFalse(thread.is_alive(), "the call waited without a limit")
        return out["value"]


class LimitTest(_Base):
    def test_a_call_behind_a_parked_call_is_answered_within_the_limit(self):
        release = self.parked()
        ran = []
        fn = self.dispatched(lambda **kw: ran.append(1) or {"success": True}, name="markers")
        result = self.in_time(lambda: asyncio.run(fn(action="list")))
        error = result["error"]
        self.assertEqual((error["code"], error["category"], error["retryable"]), ("RESOLVE_BUSY", "busy", True))
        self.assertEqual(error["state"]["busy_with"], "timeline.export")
        self.assertIs(error["state"]["same_process"], True)
        self.assertEqual(error["state"]["holder_pid"], os.getpid())
        self.assertGreaterEqual(error["state"]["age_seconds"], 0.4)
        self.assertIn("timeline.export", error["message"])
        self.assertEqual(ran, [], "a refused call must not run")
        # The call in front is not disturbed, and the next one gets its turn.
        self.assertEqual(release(), {"success": True, "who": "parked"})
        self.assertEqual(asyncio.run(fn(action="list")), {"success": True})

    def test_the_client_in_front_is_named_on_a_networked_server(self):
        with mock.patch.object(server.actor_identity, "is_networked", return_value=True), \
                mock.patch.object(server.client_session, "client_label", return_value="agent-one"):
            self.parked()
        fn = self.dispatched(lambda **kw: {"success": True}, name="markers")
        error = self.in_time(lambda: asyncio.run(fn(action="list")))["error"]
        self.assertIn("timeline.export", error["state"]["busy_with"])
        self.assertIn("agent-one", error["state"]["busy_with"])

    def test_the_async_tool_and_the_panel_have_the_same_limit(self):
        from src import analysis_dashboard

        self.parked()
        result = self.in_time(lambda: asyncio.run(server.media_analysis("summarize", {})))
        self.assertEqual(result["error"]["code"], "RESOLVE_BUSY")
        result = self.in_time(lambda: analysis_dashboard.proxy_timeline_versioning_action({"action": "list"}))
        self.assertEqual((result["code"], result["busy_with"]), ("RESOLVE_BUSY", "timeline.export"))

    def test_a_tool_declared_to_return_text_still_says_busy(self):
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError

        app = FastMCP("busy-text")

        @app.tool()
        def open_page() -> str:
            return "opened"

        server._install_threaded_tool_dispatch(app)
        release = self.parked()

        async def call():
            return await app.call_tool("open_page", {})

        def attempt():
            try:
                return repr(anyio.run(call))
            except ToolError as exc:
                return str(exc)
        text = self.in_time(attempt)
        self.assertIn("RESOLVE_BUSY", text)
        self.assertIn("timeline.export", text)
        self.assertNotIn("validation error", text)
        release()
        self.assertIn("opened", attempt())


class WaitingIsHarmlessTest(_Base):
    limit = "30"

    def test_short_overlaps_queue_and_all_succeed(self):
        inside, overlaps = [], []

        def body(**kw):
            inside.append(1)
            overlaps.append(len(inside))
            time.sleep(0.02)
            inside.pop()
            return {"success": True}

        fn = self.dispatched(body)

        async def burst():
            return await asyncio.gather(*(fn(action="read") for _ in range(12)))
        self.assertEqual(asyncio.run(burst()), [{"success": True}] * 12)
        self.assertEqual(set(overlaps), {1})

    def test_the_event_loop_runs_while_a_call_waits(self):
        release = self.parked()
        fn = self.dispatched(lambda **kw: {"success": True}, name="markers")

        async def run():
            waiting = asyncio.create_task(fn(action="list"))
            for _ in range(10):  # each turn needs a live loop
                await asyncio.sleep(0.01)
            self.assertFalse(waiting.done())
            await asyncio.to_thread(release)
            return await waiting
        self.assertEqual(self.in_time(lambda: asyncio.run(run())), {"success": True})

    def test_a_cancelled_waiter_never_runs_and_leaves_the_gate_free(self):
        release = self.parked()
        ran = []
        fn = self.dispatched(lambda **kw: ran.append(1) or {"success": True}, name="markers")

        async def run():
            # The parked call is still in front, so this returns only if the
            # cancelled waiter gave up its place.
            with anyio.move_on_after(0.3) as scope:
                await fn(action="delete")
            return scope.cancelled_caught
        self.assertTrue(self.in_time(lambda: anyio.run(run)))
        self.assertEqual(release()["who"], "parked")
        self.assertEqual(asyncio.run(fn(action="list")), {"success": True})
        self.assertEqual(ran, [1], "only the second call ran, not the cancelled one")


class TurnOrderTest(_Base):
    limit = "30"

    def _queue(self, count, order, **kwargs):
        threads = []
        for number in range(count):
            def wait_turn(number=number):
                with resolve_gate.hold(f"waiter.{number}", **kwargs):
                    order.append(number)
            thread = threading.Thread(target=wait_turn, daemon=True)
            thread.start()
            threads.append(thread)
            deadline = time.monotonic() + HANG
            while len(resolve_gate._waiters) <= number and time.monotonic() < deadline:
                time.sleep(0.005)
        return threads

    def test_calls_are_served_in_the_order_they_arrived(self):
        order = []
        with resolve_gate.hold("front"):
            threads = self._queue(6, order)
            with resolve_gate.hold("nested"):  # a nested call does not join the queue
                pass
        # Asking again straight after releasing goes to the back, not the front.
        with resolve_gate.hold("front again"):
            order.append("again")
        for thread in threads:
            thread.join(HANG)
        self.assertEqual(order, [0, 1, 2, 3, 4, 5, "again"])

    def test_a_waiter_that_gives_up_does_not_block_the_one_behind_it(self):
        order = []
        with resolve_gate.hold("front"):
            with self.assertRaises(resolve_gate.ResolveGateBusy):
                self.in_time_raises(lambda: resolve_gate.hold("gives up", timeout=0.1))
            threads = self._queue(1, order)
        threads[0].join(HANG)
        self.assertEqual(order, [0])

    def in_time_raises(self, make):
        caught = []

        def run():
            try:
                with make():
                    pass
            except resolve_gate.ResolveGateBusy as exc:
                caught.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(HANG)
        self.assertTrue(caught)
        raise caught[0]

    def test_an_unusable_limit_falls_back_to_the_default(self):
        for raw in ("inf", "nan", "soon", ""):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": raw}):
                self.assertEqual(resolve_gate.default_timeout(), resolve_gate.DEFAULT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "900"}):
            self.assertEqual(resolve_gate.default_timeout(), 900)


class OneBusyRecordTest(_Base):
    def _job(self, label):
        """A background job that stays inside Resolve until told to finish."""
        started, finish = threading.Event(), threading.Event()

        def work():
            started.set()
            finish.wait(HANG * 3)
            return {"success": True, "label": label}
        self.addCleanup(finish.set)
        return background_jobs.start_job(label, work), started, finish

    def _ended(self, job_id):
        deadline = time.monotonic() + HANG
        while time.monotonic() < deadline:
            job = background_jobs.job_status(job_id)
            if job["status"] != "running":
                return job
            time.sleep(0.02)
        self.fail(f"job still running: {job}")

    def test_a_second_long_job_is_refused_not_taken_for_a_nested_call(self):
        first, started, finish = self._job("timeline.export")
        self.assertTrue(started.wait(HANG))
        second, second_started, _ = self._job("media_pool.import_timeline")
        job = self._ended(second)
        self.assertFalse(second_started.is_set(), "two long jobs were inside Resolve together")
        self.assertEqual(job["status"], "error")
        self.assertIn("timeline.export", job["error"])
        finish.set()
        self.assertEqual(self._ended(first)["result"]["label"], "timeline.export")
        # Control: with the first one gone, the same job runs.
        third, third_started, third_finish = self._job("media_pool.import_timeline")
        self.assertTrue(third_started.wait(HANG))
        third_finish.set()
        self.assertEqual(self._ended(third)["status"], "done")

    def test_a_nested_long_call_is_part_of_the_one_around_it(self):
        with resolve_gate.hold("timeline.export"):
            with resolve_gate.long_resolve_op("timeline.export"):
                with resolve_gate.long_resolve_op("inner"):
                    self.assertIsNone(resolve_gate.wait_until_free(0))
                self.assertEqual(resolve_gate.current_long_op()["label"], "timeline.export")
        self.assertIsNone(resolve_gate.current_long_op())

    def test_other_calls_taking_turns_do_not_erase_a_running_job(self):
        """An older server on this machine may run its jobs without holding the gate."""
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def run():
            with resolve_gate.long_resolve_op("timeline.export"):
                started.set()
                finish.wait(HANG * 3)
        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(started.wait(HANG))
        with resolve_gate.hold("resolve_control.job_status"):
            self.assertEqual(self._child_sees(), "timeline.export")
        self.assertEqual(self._child_sees(), "timeline.export")
        _, _, err = server_check_now()
        self.assertEqual(err["error"]["state"]["busy_with"], "timeline.export")
        finish.set()
        deadline = time.monotonic() + HANG
        while resolve_gate.current_long_op() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self._child_sees(), "None")

    def _child(self, code):
        out = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {REPO!r})\n"
                              "from src.utils import resolve_gate as g\n" + textwrap.dedent(code)],
                             capture_output=True, text=True, timeout=60, env=dict(os.environ))
        return out.stdout.strip() or out.stderr.strip()

    def _child_sees(self):
        return self._child("print((g.current_long_op() or {}).get('label'))")

    def test_a_long_operation_in_another_process_is_refused_too(self):
        attempt = """
            try:
                with g.long_resolve_op("theirs"):
                    print("ran")
            except g.ResolveGateBusy as exc:
                print("refused:", exc.holder["label"])
        """
        with resolve_gate.long_resolve_op("ours"):
            self.assertEqual(self._child(attempt), "refused: ours")
        self.assertEqual(self._child(attempt), "ran")

    def test_a_job_names_the_client_that_started_it(self):
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def work():
            started.set()
            finish.wait(HANG * 3)
            return {"success": True}
        with mock.patch.object(server.actor_identity, "is_networked", return_value=True), \
                mock.patch.object(server.client_session, "client_label", return_value="agent-one"):
            out = server._run_maybe_background("timeline.export", {"background": True}, work)
        self.assertEqual(out["label"], "timeline.export")
        self.assertTrue(started.wait(HANG))
        _, _, err = server_check_now()
        self.assertIn("agent-one", err["error"]["state"]["busy_with"])
        finish.set()
        self._ended(out["job_id"])

    def test_the_record_stays_readable_for_an_older_server(self):
        with resolve_gate.hold("timeline.export"):
            with open(os.environ["RESOLVE_MCP_GATE_LOCK"] + ".json", encoding="utf-8") as handle:
                record = json.load(handle)
        self.assertEqual((record["label"], record["pid"]), ("timeline.export", os.getpid()))
        self.assertIsInstance(record["started_at"], float)


def unbounded_waits(source: str):
    """Lines that wait on a lock, event or condition without a limit."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            # wait(limit) has one; acquire() and wait() have none.
            if node.func.attr in {"wait", "acquire"} and not node.args and not node.keywords:
                found.append(node.lineno)
    return found


def unanswered_holds(source: str):
    """Lines that take the gate where nothing turns ResolveGateBusy into an answer."""
    found = []

    def visit(node, answered):
        if isinstance(node, ast.Try):
            caught = answered or any(
                h.type is not None and "ResolveGateBusy" in ast.unparse(h.type) for h in node.handlers)
            for child in node.body:
                visit(child, caught)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, answered)
            return
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "hold"
                and "gate" in ast.unparse(node.func.value) and not answered):
            found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, answered)
    visit(ast.parse(source), False)
    return found


class SourceGuardTest(unittest.TestCase):
    def test_the_gate_never_waits_without_a_limit(self):
        with open(resolve_gate.__file__, encoding="utf-8") as handle:
            self.assertEqual(unbounded_waits(handle.read()), [])

    def test_everything_that_takes_the_gate_answers_busy(self):
        offenders = []
        for folder, _, names in os.walk(os.path.join(REPO, "src")):
            for name in names:
                if name.endswith(".py"):
                    path = os.path.join(folder, name)
                    with open(path, encoding="utf-8") as handle:
                        source = handle.read()
                    if "gate" in source and ".hold(" in source:
                        offenders += [f"{os.path.relpath(path, REPO)}:{n}" for n in unanswered_holds(source)]
        self.assertEqual(offenders, [], "catch ResolveGateBusy and answer RESOLVE_BUSY")

    def test_the_guards_see_an_offender(self):
        self.assertEqual(unbounded_waits("a.acquire()\na.wait()\na.wait(1)\na.acquire(timeout=1)"), [1, 2])
        bare = "with resolve_gate.hold('x'):\n    pass"
        self.assertEqual(unanswered_holds(bare), [1])
        answered = "try:\n    with resolve_gate.hold('x'):\n        pass\nexcept resolve_gate.ResolveGateBusy:\n    pass"
        self.assertEqual(unanswered_holds(answered), [])


def server_check_now():
    with mock.patch.object(resolve_gate, "DEFAULT_WAIT_SECONDS", 0):
        return server._check()


if __name__ == "__main__":
    unittest.main()
