"""The output-folder rules themselves, and the files the server writes for its own use.

The per-tool table is in test_output_writers_confined.py; this module covers what
every one of those tools relies on, and the writers that take no output path.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from src.utils.mcp_import_stubs import install_mcp_stubs

install_mcp_stubs()

import src.analysis_dashboard as dashboard  # noqa: E402
import src.server as server  # noqa: E402
from src.utils import (  # noqa: E402
    analysis_memory, analysis_store, brain_edits, first_impression, log_paths, lut_files, media_analysis,
    operator_settings, output_paths, project_journal, render_progress, timeline_versioning, transport_provider,
)

SEP = os.pathsep


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="writes-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.folder("home")
        for name in ("Documents", "Movies", "Desktop", "Downloads", "Library/Preferences", "Documents/PowerShell"):
            self.folder("home", name)
        self.drive = self.folder("drive")
        self.analysis = os.path.join(self.home, "Documents", "davinci-resolve-mcp-analysis")
        for patcher in (mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}),
                        mock.patch.object(tempfile, "tempdir", self.folder("tmp")),
                        # These folders are themselves under /tmp on most Linux machines.
                        mock.patch.object(output_paths, "SHARED_TEMP_FOLDERS", ())):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(output_paths.OUTPUT_ROOT_ENV, None)
        os.environ.pop(media_analysis.ENV_ANALYSIS_ROOT, None)

    def folder(self, *parts: str) -> str:
        path = os.path.join(self.base, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def file(self, *parts: str, text: str = "keep me") -> str:
        path = os.path.join(*parts)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def read(self, path: str) -> str:
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def refusal(self, value, **kwargs) -> str:
        with self.assertRaises(output_paths.OutputPathRefused) as caught:
            output_paths.confine_output_path(value, **kwargs)
        return str(caught.exception)


class OutputFolders(Case):
    def test_the_users_usual_folders_work_without_any_setting(self) -> None:
        for name in ("Documents", "Movies", "Desktop", "Downloads"):
            path = os.path.join(self.home, name, "new", "cut.xml")
            self.assertEqual(output_paths.confine_output_path(path), path)

    def test_an_approved_folder_may_itself_be_a_link(self) -> None:
        movies = os.path.join(self.home, "Movies")
        os.rmdir(movies)
        os.symlink(self.drive, movies)
        self.assertEqual(output_paths.confine_output_path(movies, kind="dir"), movies)
        inside = os.path.join(movies, "cut.mov")
        self.assertEqual(output_paths.confine_output_path(inside), inside)
        os.symlink(self.drive, os.path.join(self.home, "Desktop", "link"))
        self.refusal(os.path.join(self.home, "Desktop", "link"), kind="dir")

    def test_home_hidden_names_settings_and_other_drives_do_not(self) -> None:
        for parts in (("cut.xml",), (".zshrc",), ("Documents", ".git", "hooks", "post-commit"),
                      ("Library", "Preferences", "x.plist"), ("Documents", "PowerShell", "profile.ps1")):
            with self.subTest(parts):
                self.refusal(os.path.join(self.home, *parts), overwrite=True)
        self.refusal(os.path.join(self.drive, "cut.xml"))

    def test_approving_home_still_protects_what_runs_or_configures(self) -> None:
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.home}):
            self.assertIn("hidden", self.refusal(os.path.join(self.home, ".zshrc")))
            self.assertIn("application settings", self.refusal(
                os.path.join(self.home, "Library", "LaunchAgents", "x.plist")))
            fine = os.path.join(self.home, "Renders", "cut.mov")
            self.assertEqual(output_paths.confine_output_path(fine), fine)

    def test_the_setting_replaces_the_list_and_default_keeps_it(self) -> None:
        on_drive, in_documents = (os.path.join(f, "cut.mov") for f in (
            self.drive, os.path.join(self.home, "Documents")))
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.drive}):
            self.assertEqual(output_paths.confine_output_path(on_drive), on_drive)
            self.refusal(in_documents)
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: f"default{SEP}{self.drive}"}):
            self.assertEqual(output_paths.confine_output_path(on_drive), on_drive)
            self.assertEqual(output_paths.confine_output_path(in_documents), in_documents)

    def test_the_refusal_says_how_the_operator_approves_the_folder(self) -> None:
        text = self.refusal(os.path.join(self.drive, "cut.mov"))
        for part in (repr(self.drive), repr(f"default{SEP}{self.drive}"), output_paths.OUTPUT_ROOT_ENV,
                     "no tool call can", "replaces the folders"):
            self.assertIn(part, text)
        self.assertNotIn("To allow", self.refusal(os.path.join(self.home, "cut.mov")), "home is never suggested")

    def test_a_parent_swapped_for_a_link_after_the_check_changes_nothing(self) -> None:
        real, other = self.folder("home", "Movies", "real"), self.folder("outside")
        link = os.path.join(self.home, "Movies", "link")
        os.symlink(real, link)
        checked = output_paths.confine_output_path(os.path.join(link, "cut.xml"))
        os.unlink(link)
        os.symlink(other, link)
        output_paths.write_text_atomically(checked, "cut")
        self.assertEqual(os.listdir(other), [])
        self.assertEqual(os.listdir(real), ["cut.xml"])

    def test_an_input_is_never_the_output_however_it_is_spelled(self) -> None:
        stem = self.file(self.home, "Movies", "dialogue.wav")
        alias = os.path.join(self.base, "alias")
        os.symlink(os.path.dirname(stem), alias)
        text = self.refusal(stem, overwrite=True, inputs=[os.path.join(alias, "dialogue.wav")])
        self.assertIn("reads that file", text)
        other = self.file(self.home, "Movies", "other.wav")
        self.assertEqual(output_paths.confine_output_path(other, overwrite=True, inputs=[stem]), other)

    def test_analysis_state_is_not_an_output(self) -> None:
        self.folder("home", "Documents", "davinci-resolve-mcp-analysis", "project")
        state = self.file(self.analysis, "project", "index.sqlite")
        self.refusal(state, overwrite=True)
        self.refusal(os.path.join(self.analysis, "project", "new.json"))
        for fine in (os.path.join(self.analysis, "outputs", "new.json"), os.path.join(self.analysis, "cut.xml")):
            self.assertEqual(output_paths.confine_output_path(fine), fine)

    def test_windows_spellings(self) -> None:
        listed = ["C:\\Users\\me\\Documents", "\\\\nas\\renders"]
        for bad in ("\\\\evil\\share\\x", "//evil/share/x", "\\\\?\\C:\\x", "C:\\Docs\\a.txt:b", "C:\\Docs\\x.xml.",
                    "C:\\Docs\\.. \\x"):
            with self.subTest(bad):
                self.assertIsNotNone(output_paths._windows_text_problem(bad, listed))
        for fine in ("C:\\Docs\\x.xml", "D:/Renders/x.mov", "\\\\NAS\\Renders\\x.mov"):
            with self.subTest(fine):
                self.assertIsNone(output_paths._windows_text_problem(fine, listed))


class AnalysisFolders(Case):
    def call(self, root):
        return server.edit_engine(action="list_plans", params={"analysis_root": root})

    def test_a_caller_cannot_send_analysis_to_an_unapproved_folder(self) -> None:
        for key in ("analysis_root", "analysisRoot", "project_root", "projectRoot"):
            with self.subTest(key):
                result = server.edit_engine(action="list_plans", params={key: self.drive})
                self.assertEqual(result["error"]["code"], "OUTPUT_PATH_REFUSED", result)
        self.assertEqual(os.listdir(self.drive), [])

    def test_the_default_the_preferred_and_an_approved_folder_work(self) -> None:
        self.folder("home", "Documents", "davinci-resolve-mcp-analysis", "p")
        for root, approved in ((os.path.join(self.analysis, "p"), None), (self.drive, self.drive)):
            self.assertIsNone(operator_settings.analysis_root_problem(root, approved=approved))
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.drive}):
            self.assertIsNone(operator_settings.analysis_root_problem(self.drive))
        self.assertNotEqual(self.call(os.path.join(self.analysis, "p")).get("error", {}).get("code"),
                            "OUTPUT_PATH_REFUSED")

    def test_another_spelling_of_the_source_folder_is_still_the_source_folder(self) -> None:
        shoot = self.folder("Shoot")
        source = self.file(shoot, "a.mov")
        alias = os.path.join(self.base, "Alias")
        os.symlink(shoot, alias)
        spellings = [os.path.join(alias, "analysis")]
        if os.path.isdir(os.path.join(self.base, "SHOOT")):
            spellings.append(os.path.join(self.base, "SHOOT", "analysis"))
        for root in spellings:
            with self.subTest(root):
                self.assertFalse(media_analysis.validate_output_root(root, [source])[0])
        self.assertTrue(media_analysis.validate_output_root(os.path.join(self.base, "analysis"), [source])[0])


class TraceReport(Case):
    def problem(self, **params):
        return server._trace_report_path_problem(params)

    def test_a_report_never_replaces_the_plan_or_another_file(self) -> None:
        job = self.folder("tmp", "job")
        plan = self.file(job, "plan.json", text="{}")
        self.assertIn("plan itself", self.problem(report_path=plan, plan_path=plan, overwrite=True))
        report = self.file(job, "report.json")
        self.assertIn("already exists", self.problem(report_path=report))
        self.assertIsNone(self.problem(report_path=report, overwrite=True))
        self.assertIsNone(self.problem(report_path=os.path.join(job, "new.json")))

    def test_the_default_is_not_a_guessable_name_in_the_temp_folder(self) -> None:
        one, two = (server._trace_report({}, {}, "apply", {}) for _ in range(2))
        for path in (one, two):
            self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
            self.assertNotEqual(os.path.realpath(os.path.dirname(path)), os.path.realpath(tempfile.gettempdir()))
        self.assertNotEqual(one, two)
        job = self.folder("tmp", "job")
        plan = self.file(job, "plan.json", text="{}")
        beside = server._trace_report({"plan_path": plan}, {}, "apply", {})
        self.assertEqual(beside, os.path.join(job, "apply-report.json"))


class OwnFiles(Case):
    def test_a_link_at_a_fixed_name_is_not_written_through(self) -> None:
        victim = self.file(self.base, "victim.txt")
        project = self.folder("project")
        analysis_memory.ensure_memory_structure(project)

        def writes(path, write):
            for name in (path, path + ".tmp"):
                if os.path.lexists(name):
                    os.unlink(name)
                os.symlink(victim, name)
            with self.subTest(path):
                try:
                    write()
                except OSError:
                    pass
                self.assertEqual(self.read(victim), "keep me")

        writes(analysis_memory.panel_state_path(project),
               lambda: analysis_memory.write_panel_state(project, {"current_view": "bin"}))
        writes(analysis_memory.decisions_path(project), lambda: analysis_memory.record_decision(
            project, title="t", description="d", author="a"))
        writes(analysis_memory.corrections_path(project), lambda: analysis_memory.record_correction(
            project, entity_type="clip", entity_uuid="u", field_path="f", previous_value=1, new_value=2, author="a"))
        os.makedirs(os.path.dirname(project_journal._journal_path(project)), exist_ok=True)
        writes(project_journal._journal_path(project),
               lambda: project_journal.append(project, kind="issue", summary="s"))
        writes(os.path.join(project, "x.jsonl"), lambda: log_paths.append_line(os.path.join(project, "x.jsonl"), "x\n"))
        with mock.patch.object(os, "O_NOFOLLOW", 0, create=True):  # as on Windows
            writes(os.path.join(project, "y.jsonl"), lambda: log_paths.append_line(os.path.join(project, "y.jsonl"), "x\n"))

    def test_the_notes_and_the_journal_are_still_written(self) -> None:
        project = self.folder("project")
        self.assertTrue(analysis_memory.record_decision(project, title="Title", description="d", author="a")["success"])
        self.assertTrue(analysis_memory.record_decision(project, title="Second", description="d", author="a")["success"])
        text = self.read(analysis_memory.decisions_path(project))
        self.assertLess(text.index("Title"), text.index("Second"))
        self.assertTrue(project_journal.append(project, kind="issue", summary="s")["success"])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes are POSIX")
    def test_a_named_pipe_in_a_logs_place_cannot_hang_the_server(self) -> None:
        pipe = os.path.join(self.base, "log.jsonl")
        os.mkfifo(pipe)
        done = []

        def append():
            try:
                log_paths.append_line(pipe, "x\n")
            except OSError as exc:
                done.append(exc)

        thread = threading.Thread(target=append, daemon=True)
        thread.start()
        thread.join(5)
        self.assertEqual(len(done), 1, "append_line did not return")

    def test_two_panel_updates_at_once_both_survive(self) -> None:
        project = self.folder("project")
        analysis_memory.ensure_memory_structure(project)
        self.both(analysis_memory, "read_panel_state",
                  lambda key: analysis_memory.write_panel_state(project, {key: 1}))
        state = analysis_memory.read_panel_state(project)
        self.assertEqual((state.get("a"), state.get("b")), (1, 1))

    def test_two_reactions_at_once_both_survive(self) -> None:
        project = self.folder("project")
        first_impression.start_pass(project, timeline_name="EP01", log_id="one")
        self.both(first_impression, "_read",
                  lambda key: first_impression.record(project, log_id="one", time_seconds=1.0, text=key))
        log = first_impression._read(first_impression._log_path(project, "one"))
        self.assertEqual(sorted(entry["text"] for entry in log["entries"]), ["a", "b"])

    def both(self, module, reader, write) -> None:
        """Run write("a") and write("b") so that, unlocked, both read before either writes."""
        original, barrier = getattr(module, reader), threading.Barrier(2)

        def slow_read(*args, **kwargs):
            value = original(*args, **kwargs)
            try:
                barrier.wait(0.3)
            except threading.BrokenBarrierError:
                pass
            return value

        with mock.patch.object(module, reader, slow_read):
            threads = [threading.Thread(target=write, args=(key,)) for key in "ab"]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

    def test_an_unreadable_edit_history_is_set_aside_not_erased(self) -> None:
        project = self.folder("base", "project")
        path = brain_edits._registry_path_for(project)
        self.file(path, text='{"entries": [tru')
        result = brain_edits.update_brain_edits_registry(project_root=project, project_name="P", summary={"a": 1})
        self.assertTrue(result["success"], result)
        self.assertEqual(len(json.loads(self.read(path))["entries"]), 1)
        aside = [n for n in os.listdir(os.path.dirname(path)) if ".unreadable-" in n]
        self.assertEqual(len(aside), 1)
        self.assertEqual(self.read(os.path.join(os.path.dirname(path), aside[0])), '{"entries": [tru')

    def test_version_names_are_file_names(self) -> None:
        for bad in ("..", "../..", "...", ".ssh", "/", ""):
            with self.subTest(bad):
                slug = timeline_versioning._slugify(bad)
                self.assertTrue(slug and not slug.startswith(".") and "/" not in slug, slug)
        self.assertEqual(timeline_versioning._slugify("Reel 01 v2.1"), "Reel_01_v2.1")

    def test_a_lut_install_replaces_a_link_instead_of_following_it(self) -> None:
        root, victim = self.folder("luts"), self.file(self.base, "victim.cube")
        cube = "LUT_3D_SIZE 2\n" + "0 0 0\n" * 8
        with mock.patch.object(lut_files, "master_lut_dir", return_value=root):
            os.makedirs(lut_files.writable_dir())
            os.symlink(victim, os.path.join(lut_files.writable_dir(), "look.cube"))
            lut_files.install_lut("look.cube", source=cube, overwrite=True)
            self.assertEqual(self.read(victim), "keep me")
            self.assertEqual(self.read(os.path.join(lut_files.writable_dir(), "look.cube")), cube)
            for bad in (".. ", "a/.. /b", "C:", "C:evil"):
                with self.subTest(bad), self.assertRaises(lut_files.LutPathError):
                    lut_files.list_luts(bad)

    def test_a_dctl_subfolder_is_never_a_drive(self) -> None:
        for bad in ("C:", "C:/Windows", "a/D:", "..", "a/../b"):
            with self.subTest(bad), self.assertRaises(ValueError):
                server._resolve_dctl_subdir(bad)
        self.assertTrue(server._resolve_dctl_subdir("looks/film"))


class Readbacks(Case):
    def test_one_unreadable_entry_does_not_hide_a_growing_render(self) -> None:
        class Entry:
            def __init__(self, size):
                self.size = size

            def is_file(self):
                return True

            def stat(self):
                if self.size is None:
                    raise PermissionError("locked")
                return mock.Mock(st_size=self.size, st_mtime_ns=5)

        scan = mock.MagicMock()
        scan.__enter__.return_value = [Entry(None), Entry(7)]
        with mock.patch.object(render_progress.os, "scandir", return_value=scan):
            signature = render_progress._output_signature({"TargetDir": self.base})
        self.assertEqual(signature[1:], (7, 5))

    def test_coverage_asks_the_store_about_the_project_folder(self) -> None:
        plan = {"success": True, "clips": [], "output_root": {"project_root": self.base}}
        with mock.patch.object(media_analysis, "build_plan", return_value=plan), \
                mock.patch.object(analysis_store, "store_divergence", return_value=[{"clip": 1}]) as asked:
            report = media_analysis.build_coverage_report(project_name="P", records=[], target={})
        asked.assert_called_once_with(self.base)
        self.assertEqual(report["summary"]["clips_store_divergent"], 1)

    def test_a_provider_frame_that_is_a_link_is_refused(self) -> None:
        secret, frame = self.file(self.base, "secret"), os.path.join(self.base, "frame.png")
        os.symlink(secret, frame)
        with mock.patch.object(transport_provider, "call", side_effect=lambda *_a, **_k: {"ok": True}):
            self.assertEqual(transport_provider.capture(frame, "live")["code"], "PROVIDER_PATH_MISMATCH")
            os.unlink(frame)
            self.file(self.base, "frame.png")
            self.assertTrue(transport_provider.capture(frame, "live")["ok"])

    def test_a_refused_step_up_does_not_list_projects_under_the_wrong_folder(self) -> None:
        tree = {(): (["Top"], ["A", "B"]), ("A",): (["InA"], []), ("B",): (["InB"], [])}

        class Manager:
            at = ()

            def GetProjectListInCurrentFolder(self): return tree[self.at][0]
            def GetFolderListInCurrentFolder(self): return tree[self.at][1]
            def GetCurrentFolder(self): return self.at[-1] if self.at else ""
            def GetCurrentDatabase(self): return {"DbName": "Local"}
            def GetCurrentProject(self): return None
            def GotoParentFolder(self): return False

            def GotoRootFolder(self):
                self.at = ()
                return True

            def OpenFolder(self, name):
                if self.at + (name,) not in tree:
                    return False
                self.at += (name,)
                return True

        manager = Manager()
        resolve = mock.Mock()
        resolve.GetProjectManager.return_value = manager
        with mock.patch.object(dashboard, "_connect_resolve_read_only", return_value=(resolve, None)):
            result = dashboard._resolve_all_project_contexts(self.base)
        found = {p["project_name"]: p["folder_path"] for p in result["projects"]}
        self.assertEqual(found, {"Top": [], "InA": ["A"], "InB": ["B"]}, result)


if __name__ == "__main__":
    unittest.main()
