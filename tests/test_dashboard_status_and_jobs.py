"""What the panel says about clips, jobs, clients and its own start is true."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import install
import src.analysis_dashboard as dash
from src.utils import media_analysis_jobs as jobs
from tests._analysis_folder import analysis_folder

REPO = Path(__file__).resolve().parents[1]


def write_report(root, key, **report):
    folder = Path(root, "clips", key)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "analysis.json").write_text(json.dumps(report), encoding="utf-8")
    return str(folder / "analysis.json")


class ClipStatus(unittest.TestCase):
    def status(self, root, key="a-0123456789ab"):
        return dash._analysis_status_by_clip(root, [{"clip_key": key}]).get(key, {}).get("analysis_status")

    def job_rows(self, root, *rows):
        """rows: (job id, status, report path, updated at)"""
        with closing(jobs._connect_jobs(root)) as conn:
            for number, (job, status, report, when) in enumerate(rows):
                conn.execute("PRAGMA foreign_keys=OFF")
                for table, values in (
                    ("jobs", {"job_id": job, "name": job, "status": "completed", "project_root": root,
                              "created_at": when, "updated_at": when}),
                    ("job_clips", {"job_id": job, "position": number, "clip_key": "a-0123456789ab", "status": status,
                                   "report_path": report, "updated_at": when, "created_at": when})):
                    columns = {c["name"]: c for c in conn.execute(f"PRAGMA table_info({table})")}
                    row = {k: v for k, v in values.items() if k in columns}
                    for name, column in columns.items():
                        if column["notnull"] and column["dflt_value"] is None and name not in row and not column["pk"]:
                            row[name] = 0 if "INT" in column["type"].upper() else "{}"
                    conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
            conn.commit()

    def test_a_report_still_waiting_for_its_pictures_is_not_analyzed(self):
        for report in ({"vision_status": "pending_host_analysis"}, {"visual": {"status": "pending_host_analysis"}}):
            with self.subTest(report=report), analysis_folder() as root:
                write_report(root, "a-0123456789ab", **report)
                self.assertEqual(self.status(root), "vision pending")

    def test_finishing_the_pictures_is_noticed(self):
        with analysis_folder() as root:
            path = write_report(root, "a-0123456789ab", visual={"status": "pending_host_analysis"})
            self.assertEqual(self.status(root), "vision pending")
            write_report(root, "a-0123456789ab", visual={"status": "ok", "clip_summary": "A beach."})
            os.utime(path, (1, 1))
            self.assertEqual(self.status(root), "analyzed")

    def test_a_finished_report_is_analyzed(self):
        for report in ({"visual": {"clip_summary": "A beach."}}, {"technical": {}}):
            with self.subTest(report=report), analysis_folder() as root:
                write_report(root, "a-0123456789ab", **report)
                self.assertEqual(self.status(root), "analyzed")

    def test_a_job_whose_report_is_gone_is_not_analyzed(self):
        for status in ("succeeded", "skipped"):
            with self.subTest(status=status), analysis_folder() as root:
                self.job_rows(root, ("j1", status, os.path.join(root, "gone", "analysis.json"), "2026-01-01T00:00:00Z"))
                self.assertEqual(self.status(root), "report missing")

    def test_the_newest_job_decides(self):
        for older, newer in (("failed", "running"), ("succeeded", "failed"), ("failed", "pending")):
            with self.subTest(older=older, newer=newer), analysis_folder() as root:
                self.job_rows(root, ("j1", older, None, "2026-01-01T00:00:00Z"), ("j2", newer, None, "2026-01-02T00:00:00Z"))
                self.assertEqual(self.status(root), newer)


class CombinedReview(unittest.TestCase):
    def test_a_clip_of_unknown_length_gives_no_false_positions(self):
        with analysis_folder() as root:
            cards = {c: {"success": True, "card": {"clip_id": c, "clip_name": c, "duration_seconds": d}, "shots": [
                {"shot_index": 1, "time_seconds_start": 1.0, "time_seconds_end": 2.0}]}
                for c, d in (("a", 10.0), ("b", None), ("c", 5.0))}
            with mock.patch.object(dash, "get_analyzed_clip", side_effect=lambda _r, c: cards.get(c, {"success": False})), \
                    mock.patch.object(dash, "get_analyzed_clip_transcript", return_value={"success": False}):
                whole = dash.combined_clip_analysis(root, {"clip_ids": ["a", "c"]})
                partly = dash.combined_clip_analysis(root, {"clip_ids": ["a", "b", "c", "gone"]})

        def starts(answer):
            return [shot["time_seconds_start"] for shot in answer["shots"]]

        self.assertEqual(starts(whole), [1.0, 11.0])
        self.assertEqual(starts(partly), [1.0, 11.0, None])
        self.assertEqual(whole["unknown_duration_clip_ids"], [])
        self.assertEqual(partly["unknown_duration_clip_ids"], ["b"])
        self.assertEqual(partly["missing_clip_ids"], ["gone"])


#: The tools a job asks for, whether or not this machine has them.
CAPS = {"tools": {"ffmpeg": {"available": True}, "ffprobe": {"available": True}},
        "transcription": {"available": True, "backends": ["fake"]}}


class BatchJobs(unittest.TestCase):
    def job(self, root, clips=1):
        paths = []
        os.mkdir(os.path.join(root, "media"))
        for number in range(clips):
            path = os.path.join(root, "media", f"clip{number}.wav")
            with open(path, "wb") as handle:
                handle.write(b"RIFF")
            paths.append(path)
        with mock.patch.object(jobs, "detect_capabilities", return_value=CAPS):
            made = jobs.create_batch_job_from_paths(
                project_name="Show", project_id="id", paths=paths, analysis_root=os.path.join(root, "analysis"),
                params={"auto_build_index": False})
        self.assertTrue(made["success"], made)
        return made["plan"]["output_root"]["project_root"], made["job"]["job_id"]

    def run_with(self, root, job_id, during, success=True):
        calls = []

        def execute(plan, **_kwargs):
            calls.append(plan)
            during(len(calls))
            return {"success": success, "clips": [{"success": success, "analysis_json": "x", "error": "broken"}]}

        with mock.patch.object(jobs, "execute_plan", side_effect=execute):
            result = jobs.run_batch_job_slice(root, job_id, max_clips=5, capabilities={})
        return result, len(calls)

    def rows(self, root, job_id):
        with closing(jobs._connect_jobs(root)) as conn:
            return (conn.execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()["status"],
                    [r["status"] for r in conn.execute("SELECT status FROM job_clips WHERE job_id = ? ORDER BY position", (job_id,))])

    def test_a_job_canceled_while_it_runs_stays_canceled(self):
        for clips in (1, 3):
            for success in (True, False):
                with self.subTest(clips=clips, success=success), analysis_folder() as base:
                    root, job_id = self.job(base, clips)
                    _, calls = self.run_with(root, job_id, lambda n: jobs.cancel_batch_job(root, job_id), success)
                    self.assertEqual(calls, 1)
                    self.assertEqual(self.rows(root, job_id), ("canceled", ["pending"] * clips))

    def test_a_clip_taken_over_by_a_later_run_is_not_answered_by_the_first(self):
        with analysis_folder() as base:
            root, job_id = self.job(base)

            def take_over(_n):
                jobs.cancel_batch_job(root, job_id)
                jobs.resume_batch_job(root, job_id)
                with closing(jobs._connect_jobs(root)) as conn:
                    conn.execute("UPDATE job_clips SET status = 'running', attempts = attempts + 1 WHERE job_id = ?", (job_id,))
                    conn.commit()

            self.run_with(root, job_id, take_over, success=False)
            self.assertEqual(self.rows(root, job_id)[1], ["running"])

    def test_an_undisturbed_job_finishes(self):
        with analysis_folder() as base:
            root, job_id = self.job(base, 2)
            self.assertEqual(self.run_with(root, job_id, lambda n: None)[0]["processed_count"], 2)
            self.assertEqual(self.rows(root, job_id), ("completed", ["succeeded"] * 2))

    def test_an_update_sees_every_running_job(self):
        with analysis_folder() as base:
            root, first = self.job(base)
            self.assertEqual(dash._list_active_batch_jobs(root), [])
            with closing(jobs._connect_jobs(root)) as conn:
                conn.execute("UPDATE jobs SET status = 'running', created_at = '2000-01-01', updated_at = '2000-01-01'")
                columns = [r["name"] for r in conn.execute("PRAGMA table_info(jobs)")]
                rest = ",".join(c for c in columns if c not in ("job_id", "status", "created_at", "updated_at"))
                for number in range(205):
                    conn.execute(f"INSERT INTO jobs (job_id, status, created_at, updated_at, {rest}) "
                                 f"SELECT ?, 'completed', '2026-01-01', '2026-01-01', {rest} FROM jobs WHERE job_id = ?",
                                 (f"later-{number}", first))
                conn.commit()
            self.assertEqual([j["job_id"] for j in dash._list_active_batch_jobs(root)], [first])

    def test_an_update_waits_for_a_job_between_two_clips(self):
        with analysis_folder() as base:
            root, job_id = self.job(base)
            with mock.patch.dict(jobs._ACTIVE_RUNNERS, {(jobs.normalize_path(root), job_id): mock.Mock(is_alive=lambda: True)}):
                self.assertEqual([j["job_id"] for j in dash._list_active_batch_jobs(root)], [job_id])


CODEX = """# mine
model = "o"

[mcp_servers.other]
command = "x"

[mcp_servers.davinci-resolve]
command = "python"
args = ["server.py"]
# allow reading
[mcp_servers.davinci-resolve.tools.timeline]
approval = "auto"

# notes about profiles
[profiles.fast]
model = "m"
"""


class CodexClient(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name, "config.toml")
        codex = next(c for c in install.MCP_CLIENTS if c["id"] == "codex")
        client = {**codex, "get_path": lambda: self.config}
        for patcher in (mock.patch.object(install, "MCP_CLIENTS", [client]),
                        mock.patch.object(dash, "_load_installer_module", return_value=(install, None))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def installed(self):
        return dash._mcp_status_payload()["clients"][0]["installed"]

    def test_an_installed_entry_is_seen_and_only_it_is_removed(self):
        self.config.write_text(CODEX, encoding="utf-8")
        self.assertTrue(self.installed())
        self.assertTrue(dash._mcp_uninstall_payload("codex")["success"])
        self.assertFalse(self.installed())
        left = self.config.read_text(encoding="utf-8")
        self.assertNotIn("davinci-resolve", left)
        for kept in ("# mine", '[mcp_servers.other]\ncommand = "x"', "# notes about profiles\n[profiles.fast]"):
            self.assertIn(kept, left)
        self.assertIn("davinci-resolve", self.config.with_suffix(".toml.backup").read_text(encoding="utf-8"))

    def test_every_way_of_writing_the_entry_is_seen(self):
        for text in ('mcp_servers.davinci-resolve.command = "x"\n', '[mcp_servers]\n"davinci-resolve" = { command = "x" }\n',
                     'mcp_servers = { davinci-resolve = { command = "x" } }\n'):
            with self.subTest(text=text):
                self.config.write_text(text, encoding="utf-8")
                self.assertTrue(self.installed())

    def test_an_entry_that_cannot_be_cut_out_safely_is_left(self):
        text = 'mcp_servers = { davinci-resolve = { command = "x" }, other = { command = "y" } }\n'
        self.config.write_text(text, encoding="utf-8")
        self.assertFalse(dash._mcp_uninstall_payload("codex")["success"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), text)

    def test_other_files_hold_no_entry(self):
        for text in ("", '[mcp_servers.other]\nargs = ["davinci-resolve"]\n', "# [mcp_servers.davinci-resolve]\n"):
            with self.subTest(text=text):
                self.config.write_text(text, encoding="utf-8")
                self.assertFalse(self.installed())
                self.assertTrue(dash._mcp_uninstall_payload("codex")["success"])
                self.assertEqual(self.config.read_text(encoding="utf-8"), text)


class FolderPicker(unittest.TestCase):
    def pick(self, **done):
        with mock.patch.object(dash.sys, "platform", "linux"), mock.patch.object(dash, "safe_run", **done) as run:
            return dash._native_directory_picker(initial=str(REPO)), run

    def test_the_window_opens_in_its_own_process_with_a_limit(self):
        answer, run = self.pick(return_value=subprocess.CompletedProcess([], 0, '{"path": "/chosen \\u00e9"}\n', ""))
        self.assertEqual(answer, {"success": True, "path": "/chosen \u00e9"})
        argv = run.call_args.args[0]
        self.assertEqual((argv[0], argv[-1]), (sys.executable, str(REPO)))
        self.assertNotIn(str(REPO), "".join(argv[1:-1]))
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_closing_it_or_a_machine_without_windows_is_answered(self):
        self.assertEqual(self.pick(return_value=subprocess.CompletedProcess([], 0, '{"path": ""}', ""))[0],
                         {"success": True, "canceled": True})
        for done in ({"return_value": subprocess.CompletedProcess([], 1, "", "no display name")},
                     {"side_effect": subprocess.TimeoutExpired("x", 1)}):
            answer = self.pick(**done)[0]
            self.assertFalse(answer["success"])
            self.assertTrue(answer["error"])


class Connecting(unittest.TestCase):
    def test_the_bridge_is_tried_when_the_scripting_module_is_missing(self):
        found = object()
        with mock.patch.dict(sys.modules, {"DaVinciResolveScript": None}), \
                mock.patch.object(dash, "_bridge_requested", return_value=False), \
                mock.patch.object(dash, "connect_resolve", return_value=found) as connect:
            resolve, error = dash._connect_resolve_read_only()
        self.assertIs(resolve, found)
        self.assertIsNone(error)
        connect.assert_called_once()

    def test_without_a_bridge_the_missing_module_is_named(self):
        with mock.patch.dict(sys.modules, {"DaVinciResolveScript": None}), \
                mock.patch.object(dash, "_bridge_requested", return_value=False), \
                mock.patch.object(dash, "connect_resolve", return_value=None):
            resolve, error = dash._connect_resolve_read_only()
        self.assertIsNone(resolve)
        self.assertIn("scripting API unavailable", error)


class AfterAnUpdate(unittest.TestCase):
    def test_the_old_version_does_not_open_the_databases(self):
        with analysis_folder() as base:
            os.makedirs(os.path.join(base, "show", "_soul"))
            with mock.patch.object(dash._timeline_brain_db, "connect") as connect:
                answer = dash._migrations_after_update()
            connect.assert_not_called()
        self.assertTrue(answer["deferred"])


class Starting(unittest.TestCase):
    def test_the_file_can_be_run_directly(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            done = subprocess.run([sys.executable, str(REPO / "src" / "analysis_dashboard.py"), "--help"], cwd=elsewhere,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                                  env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn("--project-name", done.stdout)


class ArchiveAutoSave(unittest.TestCase):
    KEY = "timeline_versioning_auto_save_after_archive"

    def test_the_setting_can_be_saved_and_is_used_by_an_archive(self):
        from src import server
        saved = {}
        with mock.patch.object(server, "_read_media_analysis_preferences", side_effect=lambda: dict(saved)), \
                mock.patch.object(server, "_read_media_analysis_preferences_strict", side_effect=lambda: dict(saved)), \
                mock.patch.object(server, "_write_media_analysis_preferences", side_effect=saved.update):
            for value in (True, False):
                with self.subTest(value=value):
                    answer = dash._setup_defaults("set_defaults", {"media_analysis": {self.KEY: value}})
                    self.assertTrue(answer["success"], answer)
                    self.assertIs(saved[self.KEY], value)
                    place = (mock.Mock(), mock.Mock(), "/show", "Show")
                    with mock.patch.object(server, "get_resolve", return_value=place[0]), \
                            mock.patch.object(server, "_destructive_versioning_provider", return_value=place), \
                            mock.patch.object(server._timeline_versioning, "archive_current_timeline", return_value={"success": True}) as archive:
                        server.timeline_versioning("archive_current", {})
                    self.assertIs(archive.call_args.kwargs["auto_save"], value)


class AiConfirmation(unittest.TestCase):
    """The confirmation covers the folder and timeline that were shown."""

    def setUp(self):
        self.folder, self.timeline = mock.Mock(), mock.Mock()
        self.folder.GetUniqueId.return_value, self.folder.GetName.return_value = "f1", "Day 1"
        self.timeline.GetUniqueId.return_value, self.timeline.GetName.return_value = "t1", "Edit"
        resolve = mock.Mock()
        project = resolve.GetProjectManager().GetCurrentProject()
        project.GetMediaPool().GetCurrentFolder.side_effect = lambda: self.folder
        project.GetCurrentTimeline.side_effect = lambda: self.timeline
        patcher = mock.patch.object(dash, "_connect_resolve_read_only", return_value=(resolve, None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def both_steps(self, op, tool, params, between):
        from src import server
        with mock.patch.object(server, tool, side_effect=[{"status": "confirmation_required", "confirm_token": "k"}, {"success": True}]) as ran:
            first = dash._run_resolve_ai_op({"op": op, "params": params})
            between()
            second = dash._run_resolve_ai_op({"op": op, "params": {**params, "confirm_token": "k"}, "confirmed_for": first.get("confirmed_for")})
        return second, ran.call_count

    CASES = (("remove_motion_blur", "folder", {"deblur_option": {}}, "folder"),
             ("generate_speech", "project_settings", {"speech_generation_settings": {"TextInput": "hi", "AddToTimeline": True}}, "timeline"))

    def test_moving_elsewhere_before_confirming_stops_it(self):
        for op, tool, params, where in self.CASES:
            with self.subTest(op=op):
                answer, calls = self.both_steps(op, tool, params, lambda: setattr(getattr(self, where).GetUniqueId, "return_value", "other"))
                self.assertEqual((answer["success"], calls), (False, 1))
                self.assertIn("changed", answer["error"])

    def test_confirming_in_place_runs_it(self):
        for op, tool, params, _where in self.CASES:
            with self.subTest(op=op):
                answer, calls = self.both_steps(op, tool, params, lambda: None)
                self.assertEqual((answer["success"], calls), (True, 2))


if __name__ == "__main__":
    unittest.main()
