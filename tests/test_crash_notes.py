"""Crash reports are matched with the change in progress; a call that keeps crashing is refused."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src.utils import change_journal, crash_notes, destructive_hook

OPERATION = "timeline.set_name"


class CrashCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="crash-notes-")
        self.addCleanup(tmp.cleanup)
        self.journal = os.path.join(tmp.name, "journal")
        self.reports = os.path.join(tmp.name, "reports")
        os.makedirs(self.journal)
        os.makedirs(self.reports)
        self.number = 0
        patches = [
            mock.patch.dict(os.environ, {"RESOLVE_MCP_CHANGE_JOURNAL_DIR": self.journal,
                                         "RESOLVE_MCP_CRASH_REPORTS_DIR": self.reports}),
            mock.patch.object(crash_notes, "_scanned", None),
            mock.patch.object(crash_notes, "_live_build", lambda: "19.1.3.7"),
            mock.patch.object(destructive_hook, "_PROVIDER", None),
            mock.patch.object(destructive_hook, "_PREFERENCE_PROVIDER", lambda key: None),
            mock.patch.object(destructive_hook, "_audit_security_event"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop(crash_notes.ALLOW_ENV, None)  # restored with the rest

    def change(self, started, ended=None, outcome="failed", operation=OPERATION, build="19.1.3.7"):
        """A made-up journal file of a process that is gone."""
        self.number += 1
        lines = [{"event": "start", "id": "a", "at": started, "operation": operation, "params": "0", "build": build}]
        if ended is not None:
            lines.append({"event": "end", "id": "a", "at": ended, "outcome": outcome})
        Path(self.journal, f"changes-999999999-{self.number:04}-0.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    def crash(self, at, *, bug_type="309", version="19.1.3", bundle_version="19.1.30007",
              bundle="com.blackmagic-design.DaVinciResolve", cut=None):
        """A made-up macOS crash report."""
        self.number += 1
        when = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f +0000")
        text = json.dumps({"app_name": "Resolve", "bug_type": bug_type, "bundleID": bundle}) + "\n" + json.dumps({
            "captureTime": when, "procName": "Resolve", "bundleInfo": {
                "CFBundleShortVersionString": version, "CFBundleVersion": bundle_version,
                "CFBundleIdentifier": bundle}}, indent=2)
        path = Path(self.reports, f"Resolve-2026-01-01-{self.number:06}.ips")
        path.write_text(text[:cut], encoding="utf-8")
        crash_notes._scanned = None  # two files in one tick of the folder's clock
        return path

    def crash_during(self, at, **kw):
        self.change(at - 1, at + 0.5, **{k: v for k, v in kw.items() if k in ("operation", "build", "outcome")})
        self.crash(at, **{k: v for k, v in kw.items() if k in ("version", "bundle_version")})

    def run_tool(self, action="set_name", params=None):
        calls = []
        tool = destructive_hook.destructive_op("timeline")(
            lambda action, params=None: calls.append(action) or {"success": True})
        return tool(action, params), calls


class Refusal(CrashCase):
    def test_the_third_try_is_refused_and_the_second_is_not(self):
        now = time.time()
        self.crash_during(now - 500)
        answer, calls = self.run_tool()
        self.assertEqual(calls, ["set_name"])  # one crash is no pattern
        self.crash_during(now - 100)
        answer, calls = self.run_tool()
        self.assertEqual(calls, [])
        self.assertEqual(answer["error"]["code"], "CRASHED_BEFORE")
        self.assertIn("crashed 2 times", answer["error"]["message"])
        self.assertIn("allow_risky_operation", answer["error"]["remediation"])
        self.assertEqual(destructive_hook._audit_security_event.call_args.kwargs["reason"], "crashed_before")

        self.assertEqual(self.run_tool("add_track")[1], ["add_track"])  # another call runs
        self.assertEqual(self.run_tool(params={"allow_risky_operation": True})[1], ["set_name"])
        with mock.patch.dict(os.environ, {crash_notes.ALLOW_ENV: f"x.y, {OPERATION}"}):
            self.assertEqual(self.run_tool()[1], ["set_name"])

    def test_quitting_is_never_refused(self):
        notes = [{"operation": "resolve_control.quit", "build": "19.1.3.7", "at": 1.0, "report": str(n)} for n in (1, 2)]
        with mock.patch.object(crash_notes, "refresh"), mock.patch.object(crash_notes, "notes", lambda: notes), \
                mock.patch.object(crash_notes, "_live_build", lambda: "19.1.3.7"):
            self.assertIsNone(crash_notes.refusal("resolve_control.quit"))
            self.assertEqual(crash_notes.status()["refused_calls"], [])

    def test_another_build_is_not_refused(self):
        now = time.time()
        self.crash_during(now - 500)
        self.crash_during(now - 100)
        for build in ("19.1.4.2", None):
            with mock.patch.object(crash_notes, "_live_build", lambda: build):
                self.assertEqual(self.run_tool()[1], ["set_name"])

    def test_two_builds_are_counted_apart(self):
        now = time.time()
        self.crash_during(now - 500)
        self.crash_during(now - 100, build="19.1.4.2", version="19.1.4", bundle_version="19.1.40002")
        self.assertEqual(self.run_tool()[1], ["set_name"])

    def test_granular_tools_are_refused_too(self):
        now = time.time()
        for operation in ("granular.set_thing", "granular.create_thing"):
            self.crash_during(now - 500, operation=operation)
            self.crash_during(now - 100, operation=operation)
            # Reports are told apart by time, so each tool needs its own moments.
            now -= 1000
        calls = []

        def set_thing() -> str:
            calls.append(1)
            return "ok"

        def create_thing():
            calls.append(1)
            return {}
        answer = destructive_hook.granular_destructive_op()(set_thing)()
        self.assertIn("CRASHED_BEFORE", answer)
        answer = destructive_hook.journaled_granular_write("create_thing", create_thing)()
        self.assertEqual(answer["error"]["code"], "CRASHED_BEFORE")
        self.assertNotIn("allow_risky_operation", answer["error"]["remediation"])  # it has no such parameter
        self.assertEqual(calls, [])

    def test_the_running_build_is_asked_for_only_after_two_crashes(self):
        live = mock.Mock(return_value="19.1.3.7")
        with mock.patch.object(crash_notes, "_live_build", live):
            self.crash_during(time.time() - 500)
            self.run_tool()
        live.assert_not_called()

    def test_a_dry_run_is_not_refused_for_it(self):
        now = time.time()
        self.crash_during(now - 500)
        self.crash_during(now - 100)
        self.assertEqual(self.run_tool(params={"dry_run": True})[0]["status"], "dry_run_unavailable")


class Matching(CrashCase):
    def during(self):
        crash_notes.refresh()
        return [note["operation"] for note in crash_notes.notes()]

    def test_the_call_that_was_running(self):
        now = time.time()
        self.change(now - 300, now - 290, operation="timeline.add_track")
        self.change(now - 200, None)  # killed with Resolve
        self.crash(now - 195)
        self.assertEqual(self.during(), [OPERATION])

    def test_a_crash_outside_every_change_names_none(self):
        now = time.time()
        self.change(now - 300, now - 290, outcome="done")
        self.change(now - 8000, None, operation="timeline.add_track")  # killed long before
        self.crash(now - 289)
        self.crash(now - 100)
        self.assertEqual(self.during(), [None, None])

    def test_the_innermost_change_is_the_one(self):
        now = time.time()
        self.change(now - 300, now - 100, operation="edit_engine.execute_swap")
        self.change(now - 200, now - 100)
        self.crash(now - 101)
        self.assertEqual(self.during(), [OPERATION])

    def test_hangs_other_programs_and_broken_files_are_not_crashes(self):
        now = time.time()
        self.change(now - 300, now - 100)
        self.crash(now - 200, bug_type="298")
        self.crash(now - 200, bundle="com.example.Resolver")
        self.crash(now - 200, cut=150)
        Path(self.reports, "Resolve_2026-01-01-000000.cpu_resource.diag").write_text("x", encoding="utf-8")
        self.assertEqual(self.during(), [])

    def test_a_report_still_being_written_is_read_later(self):
        now = time.time()
        self.change(now - 300, now - 100)
        path = self.crash(now - 200, cut=150)
        self.assertEqual(self.during(), [])
        whole = self.crash(now - 200)
        path.write_text(whole.read_text(encoding="utf-8"), encoding="utf-8")
        whole.unlink()
        self.assertEqual(self.during(), [OPERATION])

    def test_a_report_is_noted_once(self):
        self.crash_during(time.time() - 100)
        for _ in range(3):
            crash_notes._scanned = None
            self.assertEqual(self.during(), [OPERATION])
        text = Path(self.journal, "crash-notes.jsonl").read_text(encoding="utf-8")
        self.assertEqual(text.count("\n"), 1)

    def test_the_build_without_the_journal_saying_it(self):
        for version, bundle_version, build in (("19.1.3", "19.1.30007", "19.1.3.7"),
                                               ("19.1.3", "19.1.40007", None), ("21.0", "x", None)):
            self.assertEqual(crash_notes._build_from_report(
                {"version": version, "bundle_version": bundle_version}), build)

    def test_status(self):
        now = time.time()
        self.crash_during(now - 500)
        self.crash_during(now - 100)
        report = crash_notes.status()
        self.assertEqual(report["crash_count"], 2)
        self.assertEqual(report["refused_calls"],
                         [{"operation": OPERATION, "resolve_build": "19.1.3.7", "crashes": 2}])
        self.assertGreaterEqual(report["crashes"][0]["age_seconds"], 99)

    def test_no_reports_folder_and_other_systems(self):
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_CRASH_REPORTS_DIR": os.path.join(self.reports, "none")}):
            self.assertIsNone(crash_notes.refusal(OPERATION))
        with mock.patch.dict(os.environ), mock.patch.object(crash_notes.sys, "platform", "win32"):
            del os.environ["RESOLVE_MCP_CRASH_REPORTS_DIR"]
            self.assertFalse(crash_notes.status()["reports_read"])


if __name__ == "__main__":
    unittest.main()
