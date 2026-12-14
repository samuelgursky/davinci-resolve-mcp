"""A render preset can bring a target folder of its own, which no tool call was checked for.

Resolve has no getter for render settings, so the folder is read off the queued job.
"""

import os
import tempfile
import unittest
from unittest import mock

from src import server
from src.granular import project as granular
from src.utils import output_paths, render_target
from src.utils.quick_export import run_quick_export
from tests.fake_resolve import FakeResolve


class PresetFolderTest(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.allowed, self.outside = (os.path.join(base.name, name) for name in ("renders", "elsewhere"))
        os.mkdir(self.allowed)
        os.mkdir(self.outside)
        env = mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.allowed})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(render_target._preset_in_use.clear)  # the stand-ins share project ids

    def _fresh(self, folder):
        """A Resolve whose preset "Master" renders to `folder`."""
        resolve = FakeResolve()
        resolve.answer("Project.LoadRenderPreset", True)
        resolve.answer("Project.GetRenderPresetList", ["Master"])
        resolve.project.render_settings["TargetDir"] = folder
        render_target._preset_in_use.clear()
        for module in (server, granular):
            patch = mock.patch.object(module, "get_resolve", return_value=resolve)
            patch.start()
            self.addCleanup(patch.stop)
        return resolve

    WAYS = (
        ("compound", lambda: server.render("load_preset", {"name": "Master"}), lambda: server.render("add_job"),
         lambda settings: server.render("set_settings", {"settings": settings})),
        ("granular", lambda: granular.load_render_preset("Master"), lambda: granular.add_render_job(),
         lambda settings: granular.set_render_settings(settings)),
    )

    def test_a_job_that_would_render_outside_the_output_folders_is_not_left_queued(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                self.assertTrue(load()["success"])
                out = add()
                self.assertIn("OUTPUT_PATH_REFUSED", str(out))
                self.assertIn("Master", str(out))
                self.assertIsNone(out.get("job_id"))
                self.assertEqual(resolve.project.jobs, [])

    def test_a_job_that_cannot_be_taken_back_is_named(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                load()
                resolve.answer("Project.DeleteRenderJob", False)
                out = str(add())
                self.assertIn(resolve.project.jobs[0]["JobId"], out)
                self.assertIn("still in the render queue", out)

    def test_an_unreadable_folder_is_reported(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                load()
                resolve.answer("Project.GetRenderJobList", None)
                out = add()
                self.assertTrue(out["job_id"])
                self.assertIn("could not be read", str(out["warnings"]))

    def test_a_folder_inside_the_output_folders_is_used_and_named(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                self._fresh(self.allowed)
                load()
                out = add()
                self.assertTrue(out["job_id"])
                self.assertEqual(out["target_dir"], self.allowed)
                self.assertNotIn("warnings", out)

    def test_naming_a_folder_after_the_preset_settles_it(self):
        for label, load, add, set_settings in self.WAYS:
            with self.subTest(label):
                self._fresh(self.outside)
                load()
                self.assertTrue(set_settings({"TargetDir": self.allowed})["success"])
                self.assertTrue(add()["job_id"])

    def test_a_folder_the_user_chose_in_resolve_is_left_alone(self):
        for label, _, add, _ in self.WAYS:
            with self.subTest(label):
                self._fresh(self.outside)
                self.assertTrue(add()["job_id"])

    def test_a_preset_pinned_by_a_call_that_stopped_halfway_still_counts(self):
        resolve = self._fresh(self.outside)
        resolve.answer("Project.SetCurrentRenderFormatAndCodec", False)
        out = server.render("prepare_render_job", {
            "target_dir": self.allowed, "from_preset": "Master", "format": "mov", "codec": "ProRes422HQ",
            "require_temp_target": False})
        self.assertFalse(out.get("success"), out)
        self.assertIn("OUTPUT_PATH_REFUSED", str(server.render("add_job")))

    def test_a_quick_export_without_a_folder_says_it_was_not_checked(self):
        project = mock.Mock(**{"RenderWithQuickExport.return_value": {"JobStatus": "Complete"}})
        self.assertIn("was not checked", run_quick_export(project, "H.264 Master")["folder_note"])
        self.assertNotIn("folder_note", run_quick_export(project, "H.264 Master", {"TargetDir": self.allowed}))


if __name__ == "__main__":
    unittest.main()
