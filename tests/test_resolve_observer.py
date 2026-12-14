"""What the server says about Resolve from outside the scripting API.

Every log line, settings file and socket table here is invented, in the format
Resolve 19.1.3.7 writes on macOS.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from src import server
from src.utils import (render_start, resolve_gate, resolve_log, resolve_observer, resolve_prefs, resolve_runtime,
                       scripting_ports)

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 5, 4, 12, 0, 0).timestamp()

#: Words that stand for private text. None may reach an answer.
SECRET = "Zanzibar"


def line(seconds_ago, component, message, level="INFO"):
    at = datetime.fromtimestamp(NOW - seconds_ago)
    stamp = at.strftime("%Y-%m-%d %H:%M:%S") + f",{at.microsecond // 1000:03d}"
    return f"0x20a0b0c0d    | {component:<20} | {level:<5} | {stamp} | {message}\n"


START = line(3600, "Main", "Running DaVinci Resolve Studio v19.1.3.0007 (macOS/Clang arm64)")
SAVE = "SyManager.ProjectManager"
FAILED = ("Render Error: error message: Render Job 7 Failed., error string: "
          "Full resolution media not found for A001_take at dawn.mov at 01:02:03:04.")


class _Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="resolve_observer_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {resolve_log.ENV_LOG_DIR: self.tmp, "BMD_RESOLVE_CONFIG_DIR": self.tmp,
                                             "RESOLVE_MCP_RENDER_STARTS": os.path.join(self.tmp, "starts.json")})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("RESOLVE_SCRIPT_HOST", None)

    def write(self, name, text, seconds_ago=0.0):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.utime(path, (NOW - seconds_ago, NOW - seconds_ago))
        return path

    def log(self, *lines, seconds_ago=0.0):
        return self.write("ResolveDebug.txt", START + "".join(lines), seconds_ago)


class LogTest(_Files):
    def test_a_save_without_an_end_is_reported_with_its_age(self):
        self.log(line(90, SAVE, f"Start saving project {SECRET}"), line(89, SAVE, "Saving project took 13 ms"),
                 line(41, SAVE, f"Start saving project {SECRET}"), seconds_ago=41)
        facts = resolve_log.read(NOW)
        self.assertEqual(facts["unfinished"], [{"what": "project save", "age_seconds": 41.0}])
        self.assertEqual(facts["age_seconds"], 41.0)
        self.assertEqual(facts["resolve_version"], "19.1.3.7")
        self.assertIn("A project save began 41 s ago", resolve_log.sentence(facts))

    def test_control_a_finished_save_is_not_unfinished(self):
        self.log(line(41, SAVE, "Start saving project x"), line(40, SAVE, "Saving project took 13 ms"))
        facts = resolve_log.read(NOW)
        self.assertEqual(facts["unfinished"], [])
        self.assertEqual(facts["events"]["project_save_finished"], {"age_seconds": 40.0, "took_ms": 13})

    def test_a_restart_closes_what_the_last_session_left_open(self):
        self.log(line(900, SAVE, "Start saving project x"), START.replace("11:00", "11:59"))
        self.assertEqual(resolve_log.read(NOW)["unfinished"], [])

    def test_a_failed_render_names_the_file_the_timecode_and_the_clip_frame(self):
        self.log(line(31, "IO", "Failed to read clip frame 163 (valid range 0 - 162)", "WARN"),
                 line(30, "Task", f"Error occured during recording of /Volumes/{SECRET}/out.mov : Unknown error.", "ERROR"),
                 line(30, "GsManager", "Recording cancelled after 29 frames."),
                 line(29, "UI", FAILED, "ERROR"))
        facts = resolve_log.read(NOW)
        self.assertEqual(facts["last_render_failure"], {
            "age_seconds": 29.0, "job_number": 7, "reason": "Full resolution media not found",
            "file": "A001_take at dawn.mov", "timecode": "01:02:03:04",
            "clip_frame_unreadable": 163, "clip_frames_valid": [0, 162]})
        self.assertEqual(facts["last_recording_error"],
                         {"age_seconds": 30.0, "file": "out.mov", "reason": "Unknown error", "count_seen": 1})
        self.assertIn("A render failed 29 s ago", resolve_log.sentence(facts))

    def test_an_old_clip_error_is_not_tied_to_a_later_failure(self):
        self.log(line(300, "IO", "Failed to read clip frame 163 (valid range 0 - 162)"), line(29, "UI", FAILED))
        self.assertNotIn("clip_frame_unreadable", resolve_log.read(NOW)["last_render_failure"])

    def test_text_it_does_not_recognise_is_never_repeated(self):
        self.log(
            line(50, "SyManager.Signals", f"Current project pointer changed to ({SECRET}) from DB ({SECRET} : Network)"),
            line(49, "SyManager.Signals", f"Current timeline pointer ({SECRET}) is changed"),
            line(48, "SmLogger", f"Import Log (Info) - Start importing /Users/{SECRET}/a.xml"),
            line(47, "UI", f"Render Error: error string: {SECRET}, error report: {SECRET}"),
            line(46, "Task", f"Error occured during recording of /{SECRET}/o.mov : {SECRET}."),
            line(45, "Anything", f"token={SECRET}"), f"{SECRET} without columns\n")
        facts = resolve_log.read(NOW)
        self.assertTrue(facts["last_render_failure"]["reason"].startswith("unrecognised"))
        self.assertEqual(facts["last_recording_error"]["reason"], "unrecognised")
        self.assertNotIn(SECRET, json.dumps(facts) + str(resolve_log.sentence(facts)))
        self.assertIn("project_changed", facts["events"])

    def test_only_the_tail_is_read(self):
        self.log(line(800, SAVE, "Start saving project x"), *[line(5, "BtCommon", "Invalid frame number 1")] * 400)
        facts = resolve_log.read(NOW, tail_bytes=8192)
        self.assertEqual(facts["unfinished"], [])
        self.assertFalse(facts["reaches_back_to_start_of_file"])
        self.assertEqual(facts["reaches_back_seconds"], 5.0)
        self.assertEqual(facts["resolve_version"], "19.1.3.7", "the version is on the first line of the file")
        self.assertEqual(len(resolve_log.read(NOW)["unfinished"]), 1)

    def test_a_missing_or_different_file_is_unknown(self):
        self.assertEqual(resolve_log.read(NOW)["status"], "unknown")
        self.assertIsNone(resolve_log.evidence())
        self.write("ResolveDebug.txt", "2026-05-04 something else entirely\n\x00\xff\n")
        answer = resolve_log.read(NOW)
        self.assertEqual((answer["status"], answer["age_seconds"]), ("unknown", None))

    def test_a_time_in_the_future_has_no_age(self):
        self.log(line(-3600, SAVE, "Start saving project x"))
        facts = resolve_log.read(NOW)
        self.assertIsNone(facts["events"]["project_save_started"]["age_seconds"])
        self.assertNotIn("began", resolve_log.sentence(facts))

    def test_the_rotated_log_is_used_when_the_session_log_fell_behind(self):
        self.log(seconds_ago=3600)
        self.write("davinci_resolve.log", line(5, SAVE, "Start saving project x"), 5)
        self.assertEqual(len(resolve_log.read(NOW)["unfinished"]), 1)

    def test_silence_is_never_called_idle(self):
        self.log(seconds_ago=3600)
        text = resolve_log.sentence(resolve_log.read(NOW))
        self.assertIn("does not show whether Resolve is idle, waiting on a dialog, or hung", text)


USER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<!--DbAppVer="19.1.3.0007" DbPrjVer="14"-->
<SM_UserPrefs DbId="x">
 <AutoSaveDuration>10</AutoSaveDuration>
 <NumHourlyBackups>2</NumHourlyBackups>
 <IsLiveSaveEnabled>false</IsLiveSaveEnabled>
 <IsProjectLiveSaveEnabled>true</IsProjectLiveSaveEnabled>
 <LastWorkingProject>Zanzibar</LastWorkingProject>
 <ProjectBackupLocation>/Users/Zanzibar/backups</ProjectBackupLocation>
 <Panel>
  <NumDailyBackups>99</NumDailyBackups>
 </Panel>
</SM_UserPrefs>
"""
DBLIST = ("Local Database:/Users/Zanzibar/db::::DISK\n"
          "shared10.0.0.9:10.0.0.9:Zanzibar*:hunter2:shared:QPSQL\n"
          "other10.0.0.9:10.0.0.9:Zanzibar:pass:word:other:QPSQL\n\n")


class SettingsTest(_Files):
    def test_backup_settings_are_read_with_their_age(self):
        self.write("config.user.xml", USER_XML, seconds_ago=120)
        facts = resolve_prefs.settings(NOW)
        self.assertEqual((facts["age_seconds"], facts["written_by_version"]), (120.0, "19.1.3.7"))
        values = facts["values"]
        self.assertIs(values["IsLiveSaveEnabled"], False)
        self.assertIs(values["IsProjectLiveSaveEnabled"], True)
        self.assertEqual(values["NumHourlyBackups"], 2)
        self.assertIsNone(values["NumDailyBackups"], "a nested key of the same name is another setting")
        self.assertNotIn(SECRET, json.dumps(facts))

    def test_a_half_written_or_missing_file_is_unknown(self):
        self.assertEqual(resolve_prefs.settings(NOW)["status"], "unknown")
        self.write("config.user.xml", USER_XML[:300])
        self.assertEqual(resolve_prefs.settings(NOW)["status"], "unknown")

    def test_the_library_in_use_is_named_without_its_address_user_or_password(self):
        self.write("dblist.conf", DBLIST)
        self.write("activedb.conf", "disk:Local Database\nnetwork*:shared10.0.0.9\n")
        facts = resolve_prefs.library(NOW)
        self.assertEqual(facts["current"], {"type": "network", "name": "shared"})
        self.assertEqual(facts["configured"], {"disk": 1, "network": 1})
        self.assertEqual(facts["unrecognised_rows"], 1, "a password with a colon cannot be told from its neighbours")
        for private in (SECRET, "hunter2", "pass", "10.0.0.9"):
            self.assertNotIn(private, json.dumps(facts))

    def test_windows_rows_and_line_ends_are_read(self):
        self.write("dblist.conf", "Local Database:C:\\Data\\db::::DISK\r\n")
        self.write("activedb.conf", "disk*:Local Database\r\nnetwork:\r\n")
        self.assertEqual(resolve_prefs.library(NOW)["current"], {"type": "disk", "name": "Local Database"})

    def test_an_unknown_library_format_is_unknown(self):
        self.write("dblist.conf", "{\"libraries\": []}\n")
        self.assertEqual(resolve_prefs.library(NOW)["status"], "unknown")


class PortsTest(unittest.TestCase):
    def report(self, listeners, pids=frozenset({41})):
        with mock.patch.object(scripting_ports, "_listeners", return_value=(listeners, "lsof")):
            return scripting_ports.report(set(pids))

    def test_a_port_on_every_address_is_reported_and_a_local_one_is_not(self):
        facts = self.report([(41, "Resolve", "*", 15000), (41, "Resolve", "127.0.0.1", 15001),
                             (77, "fuscript", "192.0.2.4", 1144), (88, "node", "*", 8090)])
        self.assertEqual([(p["port"], p["open_to"]) for p in facts["ports"]],
                         [(1144, "one_network"), (15000, "all_networks"), (15001, "this_computer")])
        self.assertEqual(facts["reachable_from_other_computers"], [1144, 15000])
        self.assertIn("1144, 15000", facts["warning"])
        self.assertNotIn("192.0.2.4", json.dumps(facts))

    def test_control_local_ports_carry_no_warning(self):
        facts = self.report([(41, "Resolve", "127.0.0.1", 15000), (41, "Resolve", "::1", 15000)])
        self.assertEqual(facts["reachable_from_other_computers"], [])
        self.assertNotIn("warning", facts)

    def test_an_unreadable_table_is_unknown(self):
        self.assertEqual(self.report(None)["status"], "unknown")

    def test_each_system_table_is_read(self):
        lsof = "p41\ncResolve\nf18\nn*:15000\nf19\nn[::1]:9000\np77\ncfuscript\nf3\nn127.0.0.1:1144\n"
        self.assertEqual(scripting_ports.parse_lsof(lsof), [
            (41, "Resolve", "*", 15000), (41, "Resolve", "::1", 9000), (77, "fuscript", "127.0.0.1", 1144)])
        ss = ('LISTEN 0 5 0.0.0.0:15000 0.0.0.0:* users:(("resolve",pid=41,fd=18),("fuscript",pid=77,fd=18))\n'
              "LISTEN 0 5 [::]:22 [::]:*\n")
        self.assertEqual(scripting_ports.parse_ss(ss), [
            (41, "resolve", "0.0.0.0", 15000), (77, "fuscript", "0.0.0.0", 15000), (None, None, "::", 22)])
        netstat = ("\r\n  Proto  Lokale Adresse  Remoteadresse  Status  PID\r\n"
                   "  TCP    0.0.0.0:15000   0.0.0.0:0      ABH\u00d6REN  41\r\n"
                   "  TCP    [::]:15000      [::]:0         ABH\u00d6REN  41\r\n"
                   "  TCP    10.0.0.2:5000   10.0.0.3:443   HERGESTELLT  9\r\n"
                   "  UDP    0.0.0.0:123     *:*                    5\r\n")
        self.assertEqual(scripting_ports.parse_netstat_windows(netstat), [
            (41, None, "0.0.0.0", 15000), (41, None, "::", 15000)])

    def test_addresses_are_sorted_into_three_kinds(self):
        for address, kind in (("*", "all_networks"), ("::", "all_networks"), ("::ffff:0.0.0.0", "all_networks"),
                              ("127.0.1.1", "this_computer"), ("::1", "this_computer"),
                              ("::ffff:127.0.0.1", "this_computer"), ("fe80::1%en0", "one_network")):
            with self.subTest(address=address):
                self.assertEqual(scripting_ports.open_to(address), kind)

    def test_a_command_that_hangs_is_left_behind(self):
        child = mock.Mock(returncode=None, **{"poll.return_value": None})
        with mock.patch.object(scripting_ports.subprocess, "Popen", return_value=child):
            self.assertIsNone(scripting_ports.run_bounded(["lsof"], timeout=0.05))
        child.wait.assert_not_called()
        with mock.patch.object(scripting_ports.subprocess, "Popen", side_effect=FileNotFoundError()):
            self.assertIsNone(scripting_ports.run_bounded(["lsof"]))


RUNNING = {"determinable": True, "running": True, "headless": False, "instances": 1, "command_lines": []}


class ObserveTest(_Files):
    def setUp(self):
        super().setUp()
        self.mode = dict(RUNNING)
        for patch in (mock.patch.object(resolve_runtime, "runtime_mode", lambda: self.mode),
                      mock.patch.object(resolve_runtime, "running_pids", lambda: {41}),
                      mock.patch.object(scripting_ports, "run_bounded", return_value=None),
                      mock.patch.dict(render_start._memory, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def started(self, seconds_ago, name="out.mov"):
        path = os.path.join(self.tmp, "renders", name)
        with open(os.environ["RESOLVE_MCP_RENDER_STARTS"], "w", encoding="utf-8") as handle:
            json.dump({"job": [{"at": NOW - seconds_ago, "path": path}]}, handle)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def test_every_section_answers_with_nothing_to_read(self):
        facts = resolve_observer.observe(now=NOW)
        for section in ("log", "settings", "library", "ports"):
            self.assertEqual(facts[section]["status"], "unknown", section)
            self.assertTrue(facts[section]["reason"])
        self.assertIs(facts["process"]["running"], True)

    def test_a_render_whose_output_stopped_growing_may_be_stalled(self):
        path = self.started(900)
        self.log(line(5, "BtCommon", "Invalid frame number 1"))
        with open(path, "wb"):
            pass
        os.utime(path, (NOW - 400, NOW - 400))
        start = resolve_observer.observe(now=NOW)["render"]["last_start"]
        self.assertEqual((start["age_seconds"], start["output_last_grew_seconds"]), (900.0, 400.0))
        self.assertTrue(start["may_be_stalled"])

    def test_control_a_growing_or_ended_render_is_not_stalled(self):
        path = self.started(900)
        self.log(line(5, "BtCommon", "Invalid frame number 1"))
        with open(path, "wb"):
            pass
        os.utime(path, (NOW - 3, NOW - 3))
        self.assertFalse(resolve_observer.observe(now=NOW)["render"]["last_start"]["may_be_stalled"])
        os.utime(path, (NOW - 400, NOW - 400))
        self.log(line(399, "GsManager", "Finished recording 100 frames."))
        start = resolve_observer.observe(now=NOW)["render"]["last_start"]
        self.assertEqual(start["log_shows_end"], {"how": "finished", "age_seconds": 399.0})
        self.assertFalse(start["may_be_stalled"])

    def test_no_stall_is_claimed_when_the_log_does_not_reach_back_to_the_start(self):
        self.started(9000)
        self.log(line(5, "BtCommon", "Invalid frame number 1"))
        self.assertFalse(resolve_observer.observe(now=NOW)["render"]["last_start"]["may_be_stalled"])

    def test_a_missing_volume_is_named(self):
        with mock.patch.object(resolve_observer.platform, "system", return_value="Darwin"), \
                mock.patch.object(resolve_observer.os.path, "exists", return_value=False):
            self.assertEqual(resolve_observer._volume("/Volumes/Card A/renders"), ("/Volumes/Card A", False))
        with mock.patch.object(resolve_observer, "_volume", return_value=("/Volumes/Card A", False)):
            facts = resolve_observer.observe(target=self.tmp, now=NOW)
        self.assertEqual((facts["render"]["target_disk"]["volume_present"],
                          facts["render"]["target_disk"]["free_bytes"]), (False, None))
        self.assertIn("/Volumes/Card A is not there", facts["summary"])

    def test_a_folder_left_at_a_mount_point_is_not_the_volume(self):
        with mock.patch.object(resolve_observer.platform, "system", return_value="Darwin"), \
                mock.patch.object(resolve_observer.os.path, "exists", return_value=True), \
                mock.patch.object(resolve_observer.os.path, "ismount", return_value=False):
            self.assertIs(resolve_observer._volume("/Volumes/Card A/renders")[1], False)

    def test_control_free_space_of_a_folder_still_to_be_made(self):
        facts = resolve_observer.disk(os.path.join(self.tmp, "not", "yet"))
        self.assertFalse(facts["folder_exists"])
        self.assertGreater(facts["free_bytes"], 0)

    def test_a_disk_that_never_answers_does_not_hold_the_answer_or_pile_up_threads(self):
        release, asked = threading.Event(), []
        self.addCleanup(release.set)

        def stuck(_path):
            asked.append(1)
            release.wait(60)
        with mock.patch.object(resolve_observer, "_disk_facts", stuck), \
                mock.patch.object(resolve_observer, "_DISK_SECONDS", 0.05):
            real = resolve_observer._ask_disk
            with mock.patch.object(resolve_observer, "_ask_disk", lambda key, read: real(key, read, 0.05)):
                for _ in range(3):
                    self.assertEqual(resolve_observer.disk("/nowhere/x")["status"], "unknown")
        self.assertEqual(len(asked), 1)

    def test_a_resolve_on_another_computer_is_not_described_from_this_one(self):
        self.log(line(29, "UI", FAILED))
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "192.0.2.4", "DAVINCI_RESOLVE_BRIDGE": "0"}):
            facts = resolve_observer.observe(now=NOW)
            self.assertIsNone(resolve_log.evidence())
        self.assertEqual({facts[s]["status"] for s in resolve_observer.SECTIONS}, {"unknown"})

    def test_a_network_address_is_not_opened(self):
        for target in ("\\\\server\\share", "//server/share", "\\/server/share", "relative/folder", "", 5):
            with self.subTest(target=target):
                answer = server.resolve_control(action="observe", params={"target": target})
                self.assertEqual(answer["error"]["code"], "INVALID_PARAMETER")


class ErrorEvidenceTest(_Files):
    """Resolve is held by another call: the error says what the log shows."""

    def busy(self):
        return server._gate_busy_error(resolve_gate.ResolveGateBusy("timeline.export_aaf", 3.0, {"label": "timeline.export"}))

    def test_a_busy_error_carries_the_evidence(self):
        self.log(line(29, "UI", FAILED), seconds_ago=29)
        with mock.patch.object(resolve_log.time, "time", return_value=NOW):
            error = self.busy()["error"]
        self.assertEqual(error["code"], "RESOLVE_BUSY")
        self.assertIn("A render failed 29 s ago", error["state"]["resolve_evidence"])

    def test_control_without_a_log_the_error_is_as_before(self):
        self.assertNotIn("resolve_evidence", self.busy()["error"]["state"])

    def test_a_reader_that_breaks_does_not_replace_the_error(self):
        with mock.patch.object(resolve_log, "read", side_effect=RuntimeError("x")):
            self.assertEqual(self.busy()["error"]["code"], "RESOLVE_BUSY")

    def test_observe_answers_while_another_call_is_inside_resolve(self):
        self.log(line(41, SAVE, "Start saving project x"))
        inside, done = threading.Event(), threading.Event()

        def park():
            with resolve_gate.hold("timeline.export"):
                inside.set()
                done.wait(60)
        thread = threading.Thread(target=park, daemon=True)
        thread.start()
        self.assertTrue(inside.wait(20))
        self.addCleanup(thread.join, 20)
        self.addCleanup(done.set)
        with mock.patch.object(resolve_runtime, "runtime_mode", return_value=RUNNING), \
                mock.patch.object(resolve_runtime, "running_pids", return_value={41}), \
                mock.patch.object(scripting_ports, "run_bounded", return_value=None), \
                mock.patch.object(resolve_observer.time, "time", return_value=NOW), \
                mock.patch.object(server, "get_resolve", side_effect=AssertionError("asked Resolve")):
            answer = server.resolve_control(action="observe")
        self.assertTrue(answer["success"])
        self.assertIn("A project save began 41 s ago", answer["summary"])


class EvidenceGuardTest(unittest.TestCase):
    def test_every_error_about_resolve_not_answering_carries_the_evidence(self):
        tree = ast.parse((REPO / "src" / "server.py").read_text(encoding="utf-8"))
        seen, offenders = set(), []
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [n for n in ast.walk(function) if isinstance(n, ast.Call)]
            codes = {k.value.value for c in calls for k in c.keywords
                     if k.arg == "code" and isinstance(k.value, ast.Constant)}
            about = codes & {"RESOLVE_BUSY", "SCRIPTING_UNAVAILABLE"}
            seen |= about
            if about and not any(getattr(c.func, "id", "") == "_outside_evidence" for c in calls):
                offenders.append(function.name)
        self.assertEqual(seen, {"RESOLVE_BUSY", "SCRIPTING_UNAVAILABLE"})
        self.assertEqual(offenders, [], "add **_outside_evidence() to the error's state")


class PassiveGuardTest(unittest.TestCase):
    """The observer looks; it does not connect, start, signal or write."""

    MODULES = ("resolve_log", "resolve_prefs", "scripting_ports", "resolve_observer")
    NO_IMPORT = {"socket", "urllib", "requests", "signal", "http"}
    NO_NAME = {"get_resolve", "connect_resolve", "GetProjectManager", "scriptapp", "remove", "unlink", "rename",
               "replace_file", "makedirs", "mkdir", "system", "killpg", "terminate"}
    COMMANDS = {"lsof", "ss", "netstat", "ps"}

    def test_the_modules_stay_passive(self):
        commands = set()
        for module in self.MODULES:
            tree = ast.parse((REPO / "src" / "utils" / f"{module}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = {a.name.split(".")[0] for a in node.names} | {(getattr(node, "module", "") or "").split(".")[0]}
                    self.assertFalse(names & self.NO_IMPORT, f"{module}:{node.lineno}")
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                    owner = getattr(getattr(node.func, "value", None), "id", "")
                    if (owner, name) != ("platform", "system"):
                        self.assertNotIn(name, self.NO_NAME, f"{module}:{node.lineno}")
                    if name == "open":
                        self.assertEqual(ast.literal_eval(node.args[1]), "rb", f"{module}:{node.lineno}")
                if isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant):
                    if module in ("scripting_ports", "resolve_observer"):
                        commands.add(node.elts[0].value)
        self.assertEqual(commands, self.COMMANDS)


if __name__ == "__main__":
    unittest.main()
