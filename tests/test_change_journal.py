"""Every change is written down before it starts and closed after it ends."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src.utils import destructive_hook, timeline_brain_db

REPO = Path(__file__).resolve().parents[1]

#: A server process that is inside a change until somebody ends it.
_STUCK = """
import sys, time
import tests
from src.utils import destructive_hook

def {name}({signature}):
    print("inside", flush=True)
    time.sleep(600)

{call}
"""
_COMPOUND = """destructive_hook.destructive_op("timeline_item")({name})("set_property", {{"key": "Name", "value": "secret /Volumes/x"}})"""
_GRANULAR = """destructive_hook.granular_destructive_op()({name})()"""


def raw_lines(folder):
    """Read without the module under test: the files are the contract."""
    out = []
    for path in sorted(Path(folder).glob("changes-*.jsonl")):
        out += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return out


class JournalCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="change-journal-")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(timeline_brain_db.close_all)  # Windows does not delete an open database
        self.folder = os.path.join(tmp.name, "journal")
        env = mock.patch.dict(os.environ, {"RESOLVE_MCP_CHANGE_JOURNAL_DIR": self.folder})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("_PROVIDER", None), ("_PREFERENCE_PROVIDER", lambda key: None),
                            ("_audit_security_event", lambda **kw: None),
                            ("_TIMELINE_LOCK_CHECK", None)):
            patch = mock.patch.object(destructive_hook, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def kill_inside(self, call, name="edit"):
        """Start a process, end it in the middle of a change."""
        code = _STUCK.format(name=name, call=call.format(name=name),
                             signature="action, params=None" if call is _COMPOUND else "")
        child = subprocess.Popen([sys.executable, "-c", code], cwd=REPO, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            self.assertEqual(child.stdout.readline().strip(), "inside")
        finally:
            child.kill()
            child.wait()
            child.stdout.close()

    def compound(self, result=None, tool="timeline_item", body=None):
        def fn(action, params=None):
            return body() if body else (result if result is not None else {"success": True})
        return destructive_hook.destructive_op(tool)(fn)


class KilledInTheMiddle(JournalCase):
    def test_a_killed_process_leaves_one_open_entry(self):
        for call, name, operation in ((_COMPOUND, "edit", "timeline_item.set_property"),
                                      (_GRANULAR, "set_clip_color", "granular.set_clip_color")):
            with self.subTest(operation):
                shutil.rmtree(self.folder, ignore_errors=True)
                self.kill_inside(call, name)
                self.assertEqual([(line["event"], line["operation"]) for line in raw_lines(self.folder)],
                                 [("start", operation)])

    def test_the_next_server_reports_it_and_a_repeat_is_warned_then_settled(self):
        from src.utils import change_journal

        self.kill_inside(_COMPOUND)
        report = change_journal.status()
        self.assertEqual(report["unfinished_count"], 1)
        self.assertEqual(report["unfinished"][0]["operation"], "timeline_item.set_property")
        self.assertIn("age_seconds", report["unfinished"][0])

        tool = self.compound()
        other = tool("set_property", {"key": "Name", "value": "something else"})
        self.assertNotIn("warnings", other)  # another change is no repeat

        same = {"key": "Name", "value": "secret /Volumes/x"}
        failed = self.compound({"success": False, "error": "no"})("set_property", dict(same))
        self.assertIn("already have been made", failed["warnings"][-1])
        done = tool("set_property", {**same, "allow_risky_operation": True})
        self.assertTrue(done["success"])  # warned, never refused
        self.assertIn("already have been made", done["warnings"][-1])
        self.assertNotIn("warnings", tool("set_property", dict(same)))
        self.assertEqual(change_journal.status()["unfinished_count"], 0)

    def test_a_text_answer_carries_the_warning_too(self):
        self.kill_inside(_GRANULAR, "set_clip_color")

        def set_clip_color():
            return "done"
        answer = destructive_hook.granular_destructive_op()(set_clip_color)()
        self.assertTrue(answer.startswith("done\n"))
        self.assertIn("already have been made", answer)

    def test_half_a_line_at_the_end_of_a_file(self):
        from src.utils import change_journal

        self.kill_inside(_COMPOUND)
        (path,) = Path(self.folder).glob("changes-*.jsonl")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"event": "start", "id": "x", "opera')
        self.assertEqual(change_journal.status()["unfinished_count"], 1)
        self.compound()("set_property", {"key": "Name", "value": "secret /Volumes/x"})
        self.assertEqual(change_journal.status()["unfinished_count"], 0)


class WhatIsWritten(JournalCase):
    def test_start_is_on_disk_before_the_change_and_end_after(self):
        seen = []
        tool = self.compound(body=lambda: seen.extend(raw_lines(self.folder)) or {"success": True})
        tool("set_name", {"name": "Reel 1"})
        self.assertEqual([line["event"] for line in seen], ["start"])
        lines = raw_lines(self.folder)
        self.assertEqual([line["event"] for line in lines], ["start", "end"])
        self.assertEqual(lines[0]["id"], lines[1]["id"])
        self.assertEqual(lines[1]["outcome"], "done")

    def test_no_parameter_value_and_private_files(self):
        self.compound()("set_name", {"name": "Client Film", "path": "/Volumes/secret", "confirm_token": "tok"})
        text = "".join(p.read_text(encoding="utf-8") for p in Path(self.folder).iterdir())
        for value in ("Client Film", "secret", "tok"):
            self.assertNotIn(value, text)
        self.assertLessEqual(
            set(raw_lines(self.folder)[0]),
            {"event", "id", "at", "operation", "project_id", "timeline_id", "params", "build"})
        if os.name != "nt":
            for path in Path(self.folder).iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_the_hash_does_not_count_as_the_action_reading_its_params(self):
        import src.server as server
        from src.utils import change_journal

        params = server._Params({"name": "x", "nonsense": 1})
        self.assertEqual(change_journal.params_hash(params), change_journal.params_hash({"nonsense": 1, "name": "x"}))
        self.assertEqual(params.read_keys(), set())

    def test_outcomes(self):
        self.compound({"success": False, "error": "no"})("set_name", {})
        with self.assertRaises(ValueError):
            self.compound(body=lambda: int("x"))("set_name", {})
        outcomes = [line["outcome"] for line in raw_lines(self.folder) if line["event"] == "end"]
        self.assertEqual(outcomes, ["failed", "unknown"])

    def test_reads_previews_and_refusals_write_nothing(self):
        tool = self.compound()
        tool("get_name", {})
        tool("set_name", {"dry_run": True})
        self.compound(tool="edit_engine")("execute_swap", {"dry_run": True})
        with mock.patch.object(destructive_hook, "_PENDING_CONFIRM_CHECK", lambda *a: True):
            tool("set_property", {"key": "Name"})
        with mock.patch.object(destructive_hook, "_PREFERENCE_PROVIDER",
                               lambda key: key == "destructive.safe_mode"):
            self.compound(tool="timeline")("delete_clips", {})
        self.assertEqual(raw_lines(self.folder), [])

    def test_a_note_edit_that_takes_no_archive_is_still_written_down(self):
        self.compound()("set_property", {"key": "Notes", "value": "x"})
        self.assertEqual(len(raw_lines(self.folder)), 2)

    def test_ids_come_from_what_the_server_read_anyway(self):
        from src.utils import change_journal

        timeline = mock.Mock()
        timeline.GetUniqueId.return_value = "tl-1"
        timeline.GetName.return_value = "Cut"
        project = mock.Mock()
        project.GetCurrentTimeline.return_value = timeline

        def provider():
            change_journal.note_project("proj-1")
            return (mock.Mock(), project, self.folder, "P")
        with mock.patch.object(destructive_hook, "_PROVIDER", provider), \
                mock.patch.object(destructive_hook.timeline_versioning, "ensure_versioned_before_mutation",
                                  side_effect=lambda **kw: self.assertEqual(len(raw_lines(self.folder)), 1)
                                  or {"archived": True}) as archive, \
                mock.patch.object(destructive_hook.brain_edits, "log_brain_edit"), \
                mock.patch.object(change_journal, "_build_reader", lambda: "19.1.3.7"):
            self.compound()("set_property", {"key": "Name"})
        archive.assert_called_once()  # and the entry was there before the archive
        start = raw_lines(self.folder)[0]
        self.assertEqual((start["project_id"], start["timeline_id"], start["build"]),
                         ("proj-1", "tl-1", "19.1.3.7"))

    def test_a_change_inside_a_change_has_its_own_entry(self):
        inner = self.compound(tool="timeline_markers")
        self.compound(body=lambda: inner("add", {"frame": 1}))("set_name", {})
        starts = [line["operation"] for line in raw_lines(self.folder) if line["event"] == "start"]
        self.assertEqual(starts, ["timeline_item.set_name", "timeline_markers.add"])
        self.assertEqual(len(raw_lines(self.folder)), 4)

    def test_a_background_job_has_an_entry_until_the_job_ends(self):
        import threading
        from src.utils import background_jobs, change_journal

        running, finish = threading.Event(), threading.Event()

        def work():
            running.set()
            finish.wait(30)
            return {"success": True}
        self.compound(body=lambda: {"success": True, "job": background_jobs.start_job("x", work)})(
            "set_name", {"name": "n"})
        self.assertTrue(running.wait(30))
        self.assertEqual([e["ended"] is None for e in change_journal.entries()], [False, True])
        finish.set()
        deadline = time.monotonic() + 30
        while any(e["ended"] is None for e in change_journal.entries()) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual([e["outcome"] for e in change_journal.entries()], ["done", "done"])


class Doctor(JournalCase):
    def test_the_doctor_names_unfinished_changes(self):
        from scripts import doctor

        self.assertEqual([row["status"] for row in doctor.change_checks()], ["OK", "OK"])
        self.kill_inside(_COMPOUND)
        row = doctor.change_checks()[0]
        self.assertEqual(row["status"], "WARN")
        self.assertIn("timeline_item.set_property", row["detail"])


class NeverInTheWay(JournalCase):
    def test_a_journal_that_cannot_be_written_lets_the_edit_go_on_and_says_so_once(self):
        from src.utils import change_journal

        Path(self.folder).parent.joinpath("file").write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"RESOLVE_MCP_CHANGE_JOURNAL_DIR":
                                          os.path.join(os.path.dirname(self.folder), "file", "x")}), \
                mock.patch.object(change_journal, "_problem", None), \
                self.assertLogs(change_journal.logger, "WARNING") as logs:
            for _ in range(3):
                self.assertTrue(self.compound()("set_name", {})["success"])
            self.assertIn("problem", change_journal.status())
        self.assertEqual(len(logs.records), 1)

    def test_files_are_rotated_and_old_ones_go(self):
        from src.utils import change_journal

        with mock.patch.object(change_journal, "MAX_FILE_BYTES", 600):
            for _ in range(6):
                self.compound()("set_name", {})
        self.assertGreater(len(list(Path(self.folder).iterdir())), 1)
        self.assertEqual(len(raw_lines(self.folder)), 12)

        ended = Path(self.folder) / "changes-999999999-aaaa-0.jsonl"
        ended.write_text("", encoding="utf-8")
        os.utime(ended, (1, 1))
        change_journal._prune(self.folder)
        self.assertFalse(ended.exists())
        self.assertEqual(len(raw_lines(self.folder)), 12)  # this process's own files stay

    def test_the_change_of_a_running_server_is_not_reported(self):
        from src.utils import change_journal

        os.makedirs(self.folder)
        path = Path(self.folder) / f"changes-{os.getppid()}-aaaa-0.jsonl"

        def write(at):
            path.write_text(json.dumps({"event": "start", "id": "a", "at": at, "operation": "timeline.set_name",
                                        "params": "0"}) + "\n", encoding="utf-8")
        with mock.patch.object(change_journal, "_pid_alive", return_value=True):
            write(time.time())
            self.assertEqual(change_journal.status()["unfinished_count"], 0)
            write(time.time() - change_journal.LONG_OPEN_SECONDS - 60)
            self.assertEqual(change_journal.status()["unfinished_count"], 1)


class EveryWriteIsCovered(JournalCase):
    """A new write that the journal would not see fails here."""

    def test_every_granular_write_tool_is_journaled(self):
        import src.granular  # noqa: F401 - registers the tools
        from src.granular.common import mcp

        missing = [tool.name for tool in mcp._tool_manager._tools.values()
                   if not tool.annotations.readOnlyHint
                   and not getattr(tool.fn, "__granular_destructive__", None)
                   and tool.fn.__code__.co_name != "journaled"]
        self.assertEqual(missing, [])

    def test_a_granular_write_without_the_safe_mode_hook(self):
        def create_thing(name=""):
            return {"success": True}
        destructive_hook.journaled_granular_write("create_thing", create_thing)(name="Film")
        lines = raw_lines(self.folder)
        self.assertEqual([line["event"] for line in lines], ["start", "end"])
        self.assertEqual(lines[0]["operation"], "granular.create_thing")

    def test_runtime_mode_reports_it(self):
        import src.server as server

        self.kill_inside(_COMPOUND)
        mode = {"running": False, "headless": None, "instances": [], "guidance": ""}
        with mock.patch.object(server._resolve_runtime, "describe", return_value=mode):
            answer = server.resolve_control("runtime_mode")
        self.assertEqual(answer["changes"]["unfinished_count"], 1)
        self.assertIn("refused_calls", answer["crashes"])


if __name__ == "__main__":
    unittest.main()
