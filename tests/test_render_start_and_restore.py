"""Starting renders, putting render settings back, and reading a Quick Export's answer."""

import ast
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import server
from src.granular import project as granular
from tests.test_render_deliver_probe import RenderProjectStub

SRC = Path(__file__).resolve().parents[1] / "src"
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_movie(path, frames=24, *extra):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=128x72:rate=24",
                    "-frames:v", str(frames), *extra, "-y", str(path)], check=True)


class Project(RenderProjectStub):
    """The stub, with Resolve call names recorded and no GetRenderSettings unless given."""

    def __init__(self, jobs=("a", "b"), readable=False):
        super().__init__()
        self.calls = []
        self.started = []
        self.sent = []
        self.jobs = {j: {"JobId": j, "TimelineName": "T", "TargetDir": "/renders", "OutputFilename": f"{j}.mov"}
                     for j in jobs}
        if not readable:
            self.GetRenderSettings = None

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if name[:1].isupper() and callable(value):
            super().__getattribute__("calls").append(name)
        return value

    def StartRendering(self, *args):
        self.started.append(args)
        return True

    def SetRenderSettings(self, settings):
        self.sent.append(dict(settings))
        return super().SetRenderSettings(settings)


def compound(project, action, params=None):
    with mock.patch.object(server, "_check", return_value=(mock.Mock(), project, None)):
        return server.render(action, params or {})


def granular_call(project, tool, **kwargs):
    resolve = mock.Mock()
    resolve.GetProjectManager.return_value.GetCurrentProject.return_value = project
    with mock.patch.object(granular, "get_resolve", return_value=resolve):
        return tool(**kwargs)


class StartNeedsANamedJob(unittest.TestCase):
    def test_no_ids_or_an_empty_list_starts_nothing(self):
        for params in ({}, {"job_ids": []}, {"job_ids": None}, {"job_ids": "", "interactive": True},
                       {"all": "false"}, {"all": False, "job_ids": []}, {"job_ids": [""]}, {"job_ids": 3}):
            with self.subTest(params=params):
                project = Project()
                out = compound(project, "start", params)
                self.assertEqual(project.started, [], out)
                self.assertIn("all: true", str(out["error"]["message"]))
                self.assertEqual([j["job_id"] for j in out["error"]["state"]["queued_jobs"]], ["a", "b"])

    def test_granular_starts_nothing_either(self):
        for kwargs in ({}, {"job_ids": []}):
            with self.subTest(kwargs=kwargs):
                project = Project()
                out = granular_call(project, granular.start_rendering_jobs, **kwargs)
                self.assertEqual(project.started, [], out)
                self.assertIn("all: true", out["error"])
                self.assertEqual([j["job_id"] for j in out["queued_jobs"]], ["a", "b"])

    def test_both_at_once_is_refused(self):
        project = Project()
        out = compound(project, "start", {"job_ids": ["a"], "all": True})
        self.assertEqual(project.started, [])
        self.assertIn("error", out)

    def test_named_jobs_and_all_still_start(self):
        for params, expected in (({"job_ids": ["a"]}, (["a"], False)),
                                 ({"job_ids": "a"}, (["a"], False)),
                                 ({"job_ids": ["a", "b"], "interactive": True}, (["a", "b"], True)),
                                 ({"all": True}, (False,)), ({"all": "true"}, (False,))):
            with self.subTest(params=params):
                project = Project()
                self.assertIs(compound(project, "start", params)["success"], True)
                self.assertEqual(project.started, [expected])
        project = Project()
        self.assertIs(granular_call(project, granular.start_rendering_jobs, all=True)["success"], True)
        self.assertEqual(project.started, [(False,)])

    def test_a_start_costs_one_more_resolve_call(self):
        project = Project()
        compound(project, "start", {"job_ids": ["a"]})
        self.assertEqual([c for c in project.calls if "Render" in c], ["GetRenderJobList", "StartRendering"])

    def test_nothing_else_calls_the_render_everything_form(self):
        """StartRendering with fewer than two arguments names no job."""
        offenders = []
        for path in SRC.rglob("*.py"):
            if path.name == "render_start.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "StartRendering" and len(node.args) < 2):
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [], "use src/utils/render_start.start_render")


class StartNeedsItsDrive(unittest.TestCase):
    def _start(self, volume):
        project = Project()
        with mock.patch("src.utils.resolve_observer._volume", return_value=volume):
            return compound(project, "start", {"job_ids": ["a"]}), project

    def test_a_missing_volume_is_named_and_nothing_starts(self):
        out, project = self._start(("/Volumes/GONE", False))
        self.assertEqual(out["error"]["code"], "RENDER_TARGET_MISSING", out)
        self.assertIn("/Volumes/GONE", out["error"]["message"])
        self.assertEqual(project.started, [])

    def test_control_a_present_or_unknown_volume_starts(self):
        for volume in (("/Volumes/HERE", True), (None, None)):
            with self.subTest(volume=volume):
                out, project = self._start(volume)
                self.assertTrue(out.get("success"), out)
                self.assertEqual(len(project.started), 1)


class RestoreOnlyWhatWasRead(unittest.TestCase):
    def test_an_unreadable_state_is_refused_before_anything_changes(self):
        for answer in (None, lambda: None, lambda: {}, lambda: {"error": "no"}):
            with self.subTest(answer=answer):
                project = Project()
                project.GetRenderSettings = answer
                out = compound(project, "safe_set_render_settings", {"settings": {"FormatWidth": 1280}, "restore": True})
                self.assertEqual(project.sent, [], out)
                self.assertEqual(out["error"]["code"], "RENDER_SETTINGS_UNREADABLE")

    def test_only_the_changed_keys_that_were_read_go_back(self):
        project = Project(readable=True)
        project.settings = {"FormatWidth": 1920, "CustomName": "", "ColorSpaceTag": "Same as Project"}
        out = compound(project, "safe_set_render_settings", {
            "settings": {"FormatWidth": 1280, "CustomName": "x", "GammaTag": "g"}, "restore": True})
        self.assertEqual(project.sent[1:], [{"FormatWidth": 1920}])
        self.assertFalse(out["restore_success"])
        self.assertEqual(out["not_restored"], ["CustomName", "GammaTag"])

    def test_a_readable_setting_is_restored(self):
        project = Project(readable=True)
        project.settings = {"FormatWidth": 1920}
        out = compound(project, "safe_set_render_settings", {"settings": {"FormatWidth": 1280}, "restore": True})
        self.assertTrue(out["success"] and out["restore_success"], out)
        self.assertEqual(project.settings["FormatWidth"], 1920)

    def test_without_restore_nothing_is_refused(self):
        project = Project()
        out = compound(project, "safe_set_render_settings", {"settings": {"FormatWidth": 1280}})
        self.assertTrue(out["success"], out)
        self.assertEqual(project.sent, [{"FormatWidth": 1280}])

    def test_no_source_sends_a_whole_snapshot_back(self):
        offenders = []
        for path in SRC.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "SetRenderSettings" and node.args
                        and isinstance(node.args[0], (ast.Subscript, ast.Call))):
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [], "use src/utils/render_settings.restore_settings")


class SettingsThatReachResolve(unittest.TestCase):
    def test_string_booleans_are_booleans(self):
        project = Project()
        out = compound(project, "set_settings", {"settings": {"ReplaceExistingFilesInPlace": "false", "ExportVideo": "true"}})
        self.assertTrue(out["success"], out)
        self.assertEqual(project.sent, [{"ReplaceExistingFilesInPlace": False, "ExportVideo": True}])
        project = Project()
        granular_call(project, granular.set_render_settings, settings={"ReplaceExistingFilesInPlace": "false"})
        self.assertEqual(project.sent, [{"ReplaceExistingFilesInPlace": False}])

    def test_a_payload_of_unknown_keys_is_not_a_success(self):
        project = Project()
        out = compound(project, "set_settings", {"settings": {"FormatWdith": 1280}})
        self.assertEqual(project.sent, [])
        self.assertIn("FormatWdith", str(out["error"]))

    def test_a_mark_that_is_not_a_number_is_an_answer_not_a_crash(self):
        out = compound(Project(), "validate_render_settings", {"settings": {"MarkIn": "10", "MarkOut": 20}})
        self.assertIn("MarkIn must be an integer", out.get("errors", []), out)


class PrepareJob(unittest.TestCase):
    def prepare(self, project, **params):
        return compound(project, "prepare_render_job", {"target_dir": tempfile.gettempdir(), **params})

    def test_half_a_format_pair_is_refused(self):
        for half in ({"format": "mov"}, {"codec": "ProRes422HQ"}):
            for dry_run in (False, True):
                with self.subTest(half=half, dry_run=dry_run):
                    project = Project(jobs=())
                    out = self.prepare(project, dry_run=dry_run, **half)
                    self.assertIn("error", out)
                    self.assertEqual((project.sent, project.jobs), ([], {}))

    def test_a_job_that_was_not_queued_says_what_stayed_changed(self):
        project = Project(jobs=())
        project.AddRenderJob = lambda: ""
        out = self.prepare(project, format="mov", codec="ProRes422HQ")
        self.assertFalse(out["success"])
        self.assertIn("format and codec", out["left_changed"])
        self.assertIn("TargetDir", out["left_changed"])

    def test_the_probe_says_its_settings_stay(self):
        out = compound(Project(jobs=()), "render_job_lifecycle_probe", {"target_dir": tempfile.gettempdir()})
        self.assertTrue(out["success"], out)
        self.assertIn("TargetDir", out["left_changed"])

    def test_a_full_pair_is_queued(self):
        project = Project(jobs=())
        self.assertTrue(self.prepare(project, format="mov", codec="ProRes422HQ")["success"])

    def test_the_qc_spec_follows_the_final_settings(self):
        out = compound(Project(jobs=()), "prepare_delivery_job", {
            "target": "youtube", "target_dir": tempfile.gettempdir(), "require_temp_target": False,
            "settings": {"FormatWidth": 1280, "FormatHeight": 720, "ExportAudio": False}})
        self.assertTrue(out["success"], out)
        self.assertEqual((out["qc_spec"]["video"]["width"], out["qc_spec"]["video"]["height"]), (1280, 720))
        self.assertNotIn("audio", out["qc_spec"])

    def test_the_boundary_report_does_not_move_the_user(self):
        with mock.patch.object(server, "_restoring_page") as page:
            compound(Project(), "export_render_boundary_report", {"include_matrix": False})
        page.assert_called_once()


class QuickExport(unittest.TestCase):
    def run_all(self, status, write=None, custom_name=None, existing=None):
        """The three tools' answers to the same export."""
        answers = {}
        for name in ("safe", "compound", "granular"):
            with tempfile.TemporaryDirectory() as tmp:
                if existing:
                    existing(os.path.join(tmp, "old.mp4"))
                project = Project()

                def export(preset, params=None, tmp=tmp):
                    if write:
                        write(tmp)
                    return status

                project.RenderWithQuickExport = export
                params = {"TargetDir": tmp, **({"CustomName": custom_name} if custom_name else {})}
                if name == "safe":
                    out = compound(project, "safe_quick_export", {
                        "preset": "H.264", "params": params, "allow_render": True, "require_temp_target": False})
                elif name == "compound":
                    out = compound(project, "quick_export", {"preset": "H.264", "params": params})
                else:
                    out = granular_call(project, granular.render_with_quick_export, preset_name="H.264",
                                        target_dir=tmp, custom_name=custom_name)
                answers[name] = out
        return answers

    def test_failures_are_failures(self):
        def junk(tmp):
            Path(tmp, "out.mp4").write_bytes(b"x" * 2048)

        for status in ({"JobStatus": "Failed", "Error": "no disk"}, {"Error": "no disk"}, {"error": "x"}, None, {},
                       False, "Preset not found", {"JobStatus": "Cancelled", "CompletionPercentage": 40},
                       {"JobStatus": "Annullato", "CompletionPercentage": 40}, {"success": False}):
            for name, out in self.run_all(status, junk).items():
                with self.subTest(status=status, tool=name):
                    self.assertIs(out["success"], False, out)
                    self.assertTrue(out["error"])

    def test_no_file_an_empty_one_or_somebody_elses_is_not_an_export(self):
        done = {"JobStatus": "Complete", "CompletionPercentage": 100}
        for label, write in (("none", None), ("empty", lambda tmp: Path(tmp, "reel.mp4").touch()),
                             ("other", lambda tmp: Path(tmp, "notes.txt").write_text("hi", encoding="utf-8"))):
            for name, out in self.run_all(done, write, custom_name="reel").items():
                with self.subTest(file=label, tool=name):
                    self.assertIs(out["success"], False, out)

    def test_an_unplayable_file_is_not_an_export(self):
        if not HAS_FFMPEG:
            self.skipTest("ffmpeg/ffprobe not installed")
        for name, out in self.run_all({"JobStatus": "Complete"},
                                      lambda tmp: Path(tmp, "out.mp4").write_bytes(b"x" * 2048)).items():
            with self.subTest(tool=name):
                self.assertIs(out["success"], False, out)

    def test_a_real_export_passes(self):
        if not HAS_FFMPEG:
            self.skipTest("ffmpeg/ffprobe not installed")
        for status in ({"JobStatus": "Complete", "CompletionPercentage": 100},
                       {"JobStatus": "Concluso", "CompletionPercentage": 100}, {"Status": "something new"}):
            for name, out in self.run_all(status, lambda tmp: make_movie(Path(tmp, "reel.mp4")), "reel").items():
                with self.subTest(status=status, tool=name):
                    self.assertIs(out["success"], True, out)
                    self.assertEqual(len(out["outputs"]), 1)

    def test_replacing_a_file_of_the_same_name_is_an_export(self):
        if not HAS_FFMPEG:
            self.skipTest("ffmpeg/ffprobe not installed")
        for name, out in self.run_all({"JobStatus": "Complete"}, lambda tmp: make_movie(Path(tmp, "old.mp4"), 30),
                                      existing=make_movie).items():
            with self.subTest(tool=name):
                self.assertIs(out["success"], True, out)

    def test_an_export_still_running_is_reported_as_running(self):
        project = Project()
        project.RenderWithQuickExport = lambda preset, params=None: {"JobStatus": "Analyzing", "CompletionPercentage": 3}
        project.IsRenderingInProgress = lambda: True
        with tempfile.TemporaryDirectory() as tmp:
            out = compound(project, "quick_export", {"preset": "H.264", "params": {"TargetDir": tmp}})
        self.assertEqual((out["success"], out["finished"]), (True, False), out)

    def test_an_answer_that_says_nothing_is_passed_on_as_not_known(self):
        project = Project()
        project.RenderWithQuickExport = lambda preset, params=None: {"JobStatus": "Concluso"}
        out = compound(project, "quick_export", {"preset": "H.264"})
        self.assertIsNone(out["finished"])
        self.assertIn("did not say", out["note"])


class GranularResolutions(unittest.TestCase):
    def test_display_names_become_ids(self):
        project = Project()
        out = granular_call(project, granular.get_render_resolutions, format_name="QuickTime",
                            codec_name="Apple ProRes 422 HQ")
        self.assertEqual(project.resolution_queries, [("mov", "ProRes422HQ")], out)


if __name__ == "__main__":
    unittest.main()
