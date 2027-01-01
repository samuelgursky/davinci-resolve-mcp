"""Check the folder before queuing (#499), and the one a preset actually queued."""

import os
import tempfile
import unittest
from unittest import mock

from src import server
from src.granular import project as granular
from src.utils import output_paths, render_target, resolve_acquire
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
        self.addCleanup(render_target.forget_targets)  # the stand-ins share project ids
        self.addCleanup(render_target._preset_in_use.clear)

    def _fresh(self, folder=None):
        """No settings getter by default. With a folder, simulate readable settings."""
        resolve = FakeResolve()
        resolve.answer("Project.LoadRenderPreset", True)
        resolve.answer("Project.GetRenderPresetList", ["Master"])
        if folder is not None:
            resolve.project.render_settings["TargetDir"] = folder
            resolve.project.GetRenderSettings = lambda: dict(resolve.project.render_settings)
        render_target.forget_targets()
        render_target._preset_in_use.clear()
        handle = mock.patch.object(server, "resolve", resolve)
        handle.start()
        self.addCleanup(handle.stop)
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

    def assert_stopped(self, project, add):
        # Even a call that returns no id can have opened a blocking dialog.
        with mock.patch.object(project, "AddRenderJob") as queue:
            out = add()
        queue.assert_not_called()
        error = out["error"]
        if isinstance(error, dict):
            self.assertEqual(error["code"], "TARGET_DIR_REQUIRED")
            self.assertIn("set_settings", error["remediation"])
        else:
            self.assertEqual(out["code"], "TARGET_DIR_REQUIRED")
            self.assertIn("set_render_settings", error)
        self.assertIn("TargetDir", str(error))
        self.assertFalse(out.get("job_id"))

    def test_no_folder_never_calls_add_render_job(self):
        for label, _, add, set_settings in self.WAYS:
            with self.subTest(label):
                project = self._fresh().project
                self.assert_stopped(project, add)
                self.assertTrue(set_settings({"CustomName": "clip"})["success"])
                self.assert_stopped(project, add)
                if label == "compound":
                    self.assert_stopped(project, lambda: server.render("add_job", {"name": "H.264 Master"}))

    def test_an_explicit_folder_survives_partial_settings_but_not_a_preset(self):
        for label, load, add, set_settings in self.WAYS:
            with self.subTest(label):
                project = self._fresh().project
                self.assertTrue(set_settings({"TargetDir": self.allowed})["success"])
                self.assertTrue(set_settings({"CustomName": "clip"})["success"])
                self.assertTrue(add()["job_id"])
                self.assertTrue(load()["success"])
                self.assert_stopped(project, add)  # an earlier job proves nothing about the preset
                self.assertTrue(set_settings({"TargetDir": self.allowed})["success"])
                self.assertTrue(add()["job_id"])

    def test_recheck_the_folder_before_queuing(self):
        for label, _, add, set_settings in self.WAYS:
            with self.subTest(label):
                project = self._fresh().project
                with tempfile.TemporaryDirectory(dir=self.allowed) as folder:
                    self.assertTrue(set_settings({"TargetDir": folder})["success"])
                self.assert_stopped(project, add)

    def test_a_previously_allowed_target_still_has_to_be_approved(self):
        resolve = self._fresh()
        self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.outside}):
            self.assertEqual(granular.add_render_job()["code"], "OUTPUT_PATH_REFUSED")
        self.assertEqual(resolve.calls["Project.AddRenderJob"], 0)

    def test_readable_settings_override_an_earlier_write(self):
        for label, _, add, set_settings in self.WAYS:
            with self.subTest(label):
                project = self._fresh(self.allowed).project
                self.assertTrue(set_settings({"TargetDir": self.allowed})["success"])
                for value in ("", "  ", None, os.path.join(self.allowed, "gone")):
                    project.render_settings["TargetDir"] = value
                    self.assert_stopped(project, add)

    def test_never_borrow_another_projects_folder(self):
        for uid in ("other-project", "", None):
            with self.subTest(uid=uid):
                project = self._fresh().project
                if not uid:
                    project.GetUniqueId = lambda: uid
                self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
                project.GetUniqueId = lambda: uid
                self.assert_stopped(project, lambda: server.render("add_job"))

    def test_a_refused_setting_does_not_establish_a_folder(self):
        resolve = self._fresh()
        resolve.answer("Project.SetRenderSettings", False)
        self.assertFalse(granular.set_render_settings({"TargetDir": self.allowed})["success"])
        self.assert_stopped(resolve.project, granular.add_render_job)

    def test_a_failed_id_read_during_preset_load_cannot_leave_a_stale_folder(self):
        project = self._fresh().project
        self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
        with mock.patch.object(project, "GetUniqueId", side_effect=RuntimeError):
            self.assertTrue(granular.load_render_preset("Master")["success"])
        self.assert_stopped(project, granular.add_render_job)

    def test_a_preset_cannot_pass_as_a_manual_choice_when_the_id_disappears(self):
        for step in ("load", "queue"):
            with self.subTest(step=step):
                project = self._fresh(self.outside).project
                if step == "load":
                    with mock.patch.object(project, "GetUniqueId", return_value=None):
                        self.assertTrue(granular.load_render_preset("Master")["success"])
                else:
                    self.assertTrue(granular.load_render_preset("Master")["success"])
                    project.GetUniqueId = lambda: None
                with mock.patch.object(project, "AddRenderJob") as queue:
                    self.assertEqual(granular.add_render_job().get("code"), "OUTPUT_PATH_REFUSED")
                queue.assert_not_called()
                project.render_settings["TargetDir"] = self.allowed
                self.assertTrue(granular.add_render_job()["job_id"])

    def test_a_readable_empty_folder_invalidates_an_earlier_write_even_if_the_id_was_lost(self):
        for action in ("add_job", "get_settings"):
            for readback in ({"TargetDir": ""}, {"CustomName": "clip"}):
                with self.subTest(action=action, readback=readback):
                    project = self._fresh().project
                    self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
                    with mock.patch.object(project, "GetUniqueId", return_value=None), \
                            mock.patch.object(project, "GetRenderSettings", return_value=readback):
                        if action == "add_job":
                            self.assert_stopped(project, granular.add_render_job)
                        else:
                            self.assertEqual(server.render("get_settings")["settings"], readback)
                    self.assert_stopped(project, granular.add_render_job)

    def test_do_not_reuse_a_folder_contradicted_by_readback(self):
        empty = {"TargetDir": "", "CustomName": "old"}
        for settings, restore, reads in (
            ({"TargetDir": self.allowed}, False, [empty, empty]),
            ({"CustomName": "clip"}, False, [None, empty]),
            ({"CustomName": "clip"}, False, [empty, None]),
            ({"CustomName": "clip"}, True, [empty, empty]),
        ):
            with self.subTest(settings=settings, restore=restore, reads=reads):
                project = self._fresh().project
                self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
                with mock.patch.object(project, "GetRenderSettings", side_effect=reads):
                    out = server.render("safe_set_render_settings", {"settings": settings, "restore": restore})
                self.assertTrue(out["success"], out)
                self.assert_stopped(project, granular.add_render_job)

    def test_a_reopened_project_does_not_inherit_unsaved_settings_after_reconnect(self):
        project = self._fresh().project
        self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
        host = mock.Mock()
        host._is_resolve_handle_live.return_value = False
        resolve_acquire.decide(host)
        project.render_settings.clear()
        self.assert_stopped(project, granular.add_render_job)

    def test_a_reconnect_does_not_turn_a_preset_folder_into_a_manual_choice(self):
        resolve = self._fresh(self.outside)
        self.assertTrue(granular.load_render_preset("Master")["success"])
        host = mock.Mock()
        host._is_resolve_handle_live.return_value = False
        resolve_acquire.decide(host)
        self.assertEqual(granular.add_render_job().get("code"), "OUTPUT_PATH_REFUSED")
        self.assertEqual(resolve.calls["Project.AddRenderJob"], 0)

    def test_direct_reconnect_drops_the_old_folder_when_either_handle_fails(self):
        connect = getattr(server, "_try_connect_unpatched", server._try_connect)
        for dead in (True, False):
            with self.subTest(dead=dead):
                resolve = self._fresh()
                self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
                old, new = (object(), resolve) if dead else (resolve, None)
                with mock.patch.object(server, "resolve", old), mock.patch.object(server, "_connected_build_seen"), \
                        mock.patch.object(server, "connect_resolve", return_value=new):
                    self.assertIs(connect(), new)
                self.assert_stopped(resolve.project, granular.add_render_job)

    def test_a_refused_preset_path_is_not_probed_first(self):
        resolve = self._fresh(self.outside)
        self.assertTrue(granular.load_render_preset("Master")["success"])
        refused = output_paths.OutputPathRefused("network path refused")
        with mock.patch.object(output_paths, "confine_output_path", side_effect=refused), \
                mock.patch("os.path.isdir") as probe:
            result = granular.add_render_job()
        self.assertEqual(result.get("code"), "OUTPUT_PATH_REFUSED")
        self.assertNotIn(mock.call(self.outside), probe.call_args_list)
        self.assertEqual(resolve.calls["Project.AddRenderJob"], 0)

    def test_a_temporary_target_is_not_reused_after_an_incomplete_restore(self):
        project = self._fresh().project
        self.assertTrue(granular.set_render_settings({"TargetDir": self.allowed})["success"])
        with mock.patch.object(project, "GetRenderSettings", return_value={"FormatWidth": 1920}):
            out = server.render("safe_set_render_settings", {
                "settings": {"TargetDir": self.allowed}, "restore": True})
        self.assertTrue(out["success"], out)
        self.assertFalse(out["restore_success"])
        self.assert_stopped(project, granular.add_render_job)

    def test_an_unresponsive_drive_stops_local_jobs_but_remote_paths_are_not_checked_here(self):
        project = self._fresh(self.allowed).project
        with mock.patch("src.utils.resolve_observer._ask_disk", return_value=(False, None)) as disk:
            self.assert_stopped(project, granular.add_render_job)
            disk.reset_mock()
            with mock.patch("src.utils.resolve_connection.configured_remote_host", return_value="remote"):
                self.assertTrue(granular.add_render_job()["job_id"])
            disk.assert_not_called()

    def test_a_known_outside_preset_folder_is_refused_before_queuing(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                self.assertTrue(load()["success"])
                resolve.answer("Project.GetRenderJobList", None)
                out = add()
                self.assertIn("OUTPUT_PATH_REFUSED", str(out))
                self.assertIn("Master", str(out))
                self.assertIsNone(out.get("job_id"))
                self.assertEqual(resolve.project.jobs, [])
                self.assertEqual(resolve.calls["Project.AddRenderJob"], 0)

    def test_a_job_that_changed_folder_during_queuing_is_taken_back(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                resolve.project.GetRenderSettings = lambda: {"TargetDir": self.allowed}
                self.assertTrue(load()["success"])
                self.assertIn("OUTPUT_PATH_REFUSED", str(add()))
                self.assertEqual(resolve.calls["Project.DeleteRenderJob"], 1)
                self.assertEqual(resolve.project.jobs, [])

    def test_a_job_that_cannot_be_taken_back_is_named(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.outside)
                resolve.project.GetRenderSettings = lambda: {"TargetDir": self.allowed}
                load()
                resolve.answer("Project.DeleteRenderJob", False)
                out = str(add())
                self.assertIn(resolve.project.jobs[0]["JobId"], out)
                self.assertIn("still in the render queue", out)

    def test_an_unreadable_folder_is_reported(self):
        for label, load, add, _ in self.WAYS:
            with self.subTest(label):
                resolve = self._fresh(self.allowed)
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
