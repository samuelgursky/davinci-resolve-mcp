"""An action that does not need Resolve never calls it, and never waits for it.

Every tool call used to read Resolve's state before and after its body, and every
call queued for the gate first. Polling a background job or reading a help text
therefore parked behind whatever Resolve was busy with.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from src import server
from src.utils import background_jobs, execution_lifecycle, resolve_gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANG = 20
REAL_TRY_CONNECT = server._try_connect

#: Parameters for the marked actions that need some to get past their own checks.
PARAMS = {
    # A timeline named along with a help request must not be switched to.
    ("timeline", "action_help"): {"timeline_id": "id-2"},
    ("timeline_item_color", "action_help"): {"name": "set_cdl"},
    ("graph", "action_help"): {"name": "set_lut"},
    ("resolve_control", "close_dialog"): {"title": "Preferences"},
    ("resolve_control", "search_api"): {"pattern": "GetName"},
    ("resolve_control", "describe_api"): {"symbol": "Timeline.GetName"},
    ("resolve_control", "api_truth"): {"query": "OpenPage"},
    ("resolve_control", "check_version_support"): {"symbol": "Project.GetName"},
    ("resolve_control", "report_issue"): {"kind": "bug", "title": "t", "summary": "s"},
    ("resolve_control", "export_execution_report"): {"execution_id": "none"},
    ("resolve_control", "clear_executions"): {"dry_run": True},
    ("resolve_control", "end_execution"): {"execution_id": "none"},
    ("knowledge", "get"): {"topic": "tighten"},
    ("knowledge", "search"): {"query": "grade"},
    ("fuse_plugin", "read"): {"name": "NoSuchFuse"},
    ("fuse_plugin", "validate"): {"source": "x"},
    ("fuse_plugin", "template"): {"kind": "color_matrix", "name": "T"},
    ("dctl", "read"): {"name": "NoSuchDctl"},
    ("dctl", "validate"): {"source": "x"},
    ("dctl", "template"): {"kind": "transform", "name": "T"},
    ("script_plugin", "read"): {"name": "NoSuchScript", "category": "Utility"},
    ("script_plugin", "validate"): {"source": "x"},
    ("script_plugin", "template"): {"kind": "scaffold", "name": "T"},
}


class CountingResolve:
    """Answers the calls the state hook makes, and records every one."""

    VALUES = {
        "GetName": "Show", "GetUniqueId": "id-1", "GetVersionString": "21.2.1.7", "GetVersion": [21, 2, 1, 7, ""],
        "GetProductName": "DaVinci Resolve Studio", "GetStartFrame": 0, "GetEndFrame": 100, "GetTrackCount": 1,
        "GetCurrentPage": "edit", "GetTimelineCount": 1,
    }

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*_args):
            self.calls.append(name)
            return self.VALUES.get(name, self)
        return call


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="connection_free_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.resolve = fake = CountingResolve()

        def connect():
            fake.calls.append("connect")
            return fake
        for patch in (
            mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_LOCK": os.path.join(self.tmp, "gate.lock"),
                                         "RESOLVE_MCP_GATE_TIMEOUT": "10"}),
            mock.patch.object(server, "resolve", fake),
            mock.patch.object(server, "_try_connect", connect),
            mock.patch.object(server, "get_resolve", connect),
            # The ui_state action would inspect the operator's open dialogs.
            mock.patch("src.utils.resolve_ui_state.resolve_focus.target_pid", return_value=(None, "No test window.")),
            # The close_dialog action would click Cancel in the operator's open dialog.
            mock.patch("src.utils.resolve_dialog_close.cancel",
                       return_value={"closed": False, "code": "NO_DIALOG", "error": "No test dialog."}),
            # The panel actions would start or stop a real process.
            mock.patch.object(server, "_open_control_panel", lambda p: {"success": True}),
            mock.patch.object(server, "_close_control_panel", lambda: {"success": True}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, tool_name, action, params=None):
        """The action as a client reaches it, through the server's real dispatch."""
        body = getattr(server, tool_name)
        if not inspect.iscoroutinefunction(body):
            tool = type("T", (), {"fn": staticmethod(body), "is_async": False, "name": tool_name})()
            app = type("F", (), {})()
            app._tool_manager = type("M", (), {"_tools": {tool_name: tool}})()
            self.assertEqual(server._install_threaded_tool_dispatch(app), 1)
            body = tool.fn
        return asyncio.run(body(action=action, params=dict(params or {})))

    def park(self, label="timeline.export"):
        """Another call inside Resolve until the test ends."""
        inside, done = threading.Event(), threading.Event()

        def run():
            with resolve_gate.hold(label):
                inside.set()
                done.wait(HANG * 3)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(inside.wait(HANG))
        self.addCleanup(thread.join, HANG)
        self.addCleanup(done.set)


NAMED = [
    ("resolve_control", "job_status"), ("resolve_control", "list_jobs"), ("resolve_control", "api_truth"),
    ("knowledge", "topics"), ("knowledge", "get"), ("setup", "schema"), ("setup", "get_defaults"),
    ("timeline", "action_help"),
]


class ZeroCallsTest(_Base):
    def _params(self, pair):
        if pair == ("resolve_control", "job_status"):
            return {"job_id": background_jobs.start_job("t", lambda: {"success": True})}
        return PARAMS.get(pair)

    def test_the_polls_and_help_texts_make_no_call(self):
        for pair in NAMED:
            with self.subTest(pair=pair):
                self.resolve.calls.clear()
                self.assertIsNone(self.call(*pair, self._params(pair)).get("error"))
                self.assertEqual(self.resolve.calls, [])

    def test_they_answer_at_once_while_another_call_is_parked(self):
        job_id = background_jobs.start_job("t", lambda: {"success": True})
        self.call("knowledge", "topics")  # the index is built once, on first use
        self.park()
        for pair in NAMED:
            with self.subTest(pair=pair):
                params = {"job_id": job_id} if pair[1] == "job_status" else PARAMS.get(pair)
                start = time.monotonic()
                result = self.call(*pair, params)
                self.assertLess(time.monotonic() - start, 1.0)
                self.assertIsNone(result.get("error"))

    def test_every_marked_action_makes_no_call_and_is_a_real_action(self):
        for pair in sorted(execution_lifecycle.CONNECTION_FREE_ACTIONS):
            with self.subTest(pair=pair):
                self.resolve.calls.clear()
                result = self.call(*pair, self._params(pair))
                self.assertEqual(self.resolve.calls, [])
                self.assertNotIn("Unknown action", str(result.get("error")))

    def test_control_a_real_action_is_read_before_and_after(self):
        result = self.call("resolve_control", "get_page")
        self.assertEqual(result["page"], "edit")
        page = self.resolve.calls.index("GetCurrentPage")
        self.assertIn("GetEndFrame", self.resolve.calls[:page], "no state was read before the call")
        self.assertIn("GetEndFrame", self.resolve.calls[page:], "no state was read after the call")

    def test_control_a_real_action_still_waits_for_the_call_in_front(self):
        self.park()
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_TIMEOUT": "0.3"}):
            result = self.call("resolve_control", "get_page")
        self.assertEqual(result["error"]["code"], "RESOLVE_BUSY")
        self.assertEqual(self.resolve.calls, [])

    def test_the_version_is_known_without_asking_again(self):
        with mock.patch.object(server, "connect_resolve", return_value=self.resolve), \
                mock.patch.object(server, "dvr_script", object()):
            REAL_TRY_CONNECT()
        self.resolve.calls.clear()
        self.assertEqual(self.call("resolve_control", "api_truth", {"query": "x"})["live_version"], "21.2.1.7")
        self.assertEqual(
            self.call("resolve_control", "check_version_support", {"symbol": "x"})["live_version"], "21.2.1.7")
        self.assertEqual(self.resolve.calls, [])


class FollowedJobTest(_Base):
    """A job Resolve works on by itself is asked about only when Resolve is free."""

    def _followed(self, follow):
        job_id = background_jobs.start_job("t", lambda: {"success": True}, follow=follow)
        deadline = time.monotonic() + HANG
        while not background_jobs._jobs[job_id]["following"] and time.monotonic() < deadline:
            time.sleep(0.01)
        return job_id

    def test_it_is_not_asked_while_another_call_holds_the_gate(self):
        asked = []
        job_id = self._followed(lambda result: asked.append(1) or (True, result, "Complete"))
        self.park()
        start = time.monotonic()
        self.assertEqual(self.call("resolve_control", "job_status", {"job_id": job_id})["status"], "running")
        self.call("resolve_control", "list_jobs")
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(asked, [])

    def test_a_status_call_parked_in_resolve_does_not_hold_up_the_answer(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        asked = []

        def follow(result):
            asked.append(1)
            stuck.wait(HANG * 3)
            return True, result, "Complete"
        job_id = self._followed(follow)
        start = time.monotonic()
        for _ in range(2):
            self.assertEqual(self.call("resolve_control", "job_status", {"job_id": job_id})["status"], "running")
        self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(asked, [1], "a second question was queued behind the first")

    def test_control_it_is_asked_under_the_gate_and_ends(self):
        held = []

        def follow(result):
            held.append(resolve_gate.held_by_current_thread())
            return True, result, "Complete"
        job_id = self._followed(follow)
        self.assertEqual(self.call("resolve_control", "job_status", {"job_id": job_id})["status"], "done")
        self.assertEqual(held, [True])


class DocsGuardTest(unittest.TestCase):
    #: They say "no connection needed" and answer without one, but read Resolve when it is there.
    READS_WHEN_CONNECTED = {"inspect_operation", "runtime_mode"}

    def test_an_action_documented_as_needing_no_connection_is_marked(self):
        with open(server.__file__, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        offenders, seen = [], 0
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not any(
                    "mcp.tool" in ast.unparse(d) for d in node.decorator_list):
                continue
            name = None
            for line in (ast.get_docstring(node) or "").splitlines():
                match = re.match(r"\s*([a-z_]+)\(.*?\) ->", line)
                name = match.group(1) if match else name
                if name and re.search(r"no connection needed", line, re.I) and name not in self.READS_WHEN_CONNECTED:
                    seen += 1
                    if (node.name, name) not in execution_lifecycle.CONNECTION_FREE_ACTIONS:
                        offenders.append(f"{node.name}.{name}")
        self.assertGreater(seen, 5)
        self.assertEqual(offenders, [], "mark it in execution_lifecycle.CONNECTION_FREE_ACTIONS")


if __name__ == "__main__":
    unittest.main()
