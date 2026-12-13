"""Leaving the open project never loses work, and nothing is written to the wrong one.

Creating or loading a project replaces the open one and drops what it had not saved,
without a prompt an API caller can see (api_truth, ProjectManager.CreateProject). The
tools called Resolve directly, so every way of leaving a project had its own gaps.
All of them now go through `src/utils/project_switch.py`. Each test here drives the real
tool against a project manager that records lost work.
"""

from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import src.server as s
from src import analysis_dashboard as dashboard
from src.granular import project as granular
from src.utils import cloud_operations, project_cleanup, project_spec, timeline_brain_db
from tests.fake_project_manager import OK, UNTITLED, FakeProject, FakeProjectManager, FakeResolve

SRC = Path(__file__).resolve().parent.parent / "src"


def _failed(result) -> bool:
    if isinstance(result, str):
        return "success" not in result.lower()
    return not result.get("success")


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(timeline_brain_db.close_all)  # Windows cannot delete an open file
        self.tmp = tmp.name
        self.drp = os.path.join(self.tmp, "in.drp")
        Path(self.drp).write_text("x", encoding="utf-8")
        for patcher in (mock.patch.object(project_cleanup.time, "sleep"),):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_with(self, pm, call):
        resolve = FakeResolve(pm)
        with mock.patch.object(s, "get_resolve", return_value=resolve), \
                mock.patch.object(granular, "get_resolve", return_value=resolve), \
                mock.patch.object(granular, "get_current_project",
                                  side_effect=lambda: (pm, pm.GetCurrentProject())), \
                mock.patch.object(dashboard, "_connect_resolve_read_only", return_value=(resolve, None)):
            return call()

    def leaving_calls(self):
        """(label, call, Resolve method it ends in) for every tool that leaves or may leave the open project."""
        cloud = {"project_name": "Cloud", "media_path": self.tmp}
        db = {"DbType": "Disk", "DbName": "Other"}
        mcp = "_mcp_x"
        return [
            ("create", lambda: s.project_manager("create", {"name": "New"}), "CreateProject"),
            ("load", lambda: s.project_manager("load", {"name": "Other Show"}), "LoadProject"),
            ("close", lambda: s.project_manager("close"), "CloseProject"),
            ("delete", lambda: s.project_manager("delete", {"name": "Client Show", "close_current": True}), "CloseProject"),
            ("import_project", lambda: s.project_manager("import_project", {"path": self.drp}), "ImportProject"),
            ("restore", lambda: s.project_manager("restore", {"path": self.drp}), "RestoreProject"),
            ("safe_project_create", lambda: s.project_manager("safe_project_create", {"name": mcp}), "CreateProject"),
            ("safe_project_import", lambda: s.project_manager("safe_project_import", {"name": mcp, "path": self.drp}), "ImportProject"),
            ("safe_project_restore", lambda: s.project_manager("safe_project_restore", {"name": mcp, "path": self.drp}), "RestoreProject"),
            ("safe_project_delete", lambda: s.project_manager("safe_project_delete", {
                "name": "Client Show", "close_current": True, "allow_non_mcp_name": True}), "CloseProject"),
            ("safe_set_current_database", lambda: s.project_manager("safe_set_current_database", {
                "db_info": db, "allow_switch": True, "dry_run": False}), "SetCurrentDatabase"),
            ("set_current", lambda: s.project_manager_database("set_current", {"db_info": db}), "SetCurrentDatabase"),
            ("cloud create", lambda: s.project_manager_cloud("create", {"settings": cloud}), "CreateCloudProject"),
            ("cloud load", lambda: s.project_manager_cloud("load", {"settings": cloud}), "LoadCloudProject"),
            ("cloud import", lambda: s.project_manager_cloud("import_project", {"path": self.drp, "settings": cloud}), "ImportCloudProject"),
            ("cloud restore", lambda: s.project_manager_cloud("restore", {"folder_path": self.tmp, "settings": cloud}), "RestoreCloudProject"),
            ("granular create", lambda: granular.create_project("New"), "CreateProject"),
            ("granular open", lambda: granular.open_project("Other Show"), "LoadProject"),
            ("granular close", lambda: granular.close_project(), "CloseProject"),
            ("granular import", lambda: granular.import_project_from_file(self.drp), "ImportProject"),
            ("granular restore", lambda: granular.restore_project(self.drp), "RestoreProject"),
            ("granular database", lambda: granular.set_current_database(db), "SetCurrentDatabase"),
            ("granular cloud load", lambda: granular.load_cloud_project("Cloud", self.tmp), "LoadCloudProject"),
            ("cloud helper create", lambda: cloud_operations.create_cloud_project(
                granular.get_resolve(), project_name="Cloud"), "CreateCloudProject"),
            ("cloud helper load", lambda: cloud_operations.load_cloud_project(
                granular.get_resolve(), project_name="Cloud"), "LoadCloudProject"),
            ("cloud helper import", lambda: cloud_operations.import_cloud_project(
                granular.get_resolve(), self.drp, project_name="Cloud"), "ImportCloudProject"),
            ("cloud helper restore", lambda: cloud_operations.restore_cloud_project(
                granular.get_resolve(), self.tmp, project_name="Cloud"), "RestoreCloudProject"),
            ("panel load", lambda: dashboard._load_resolve_project_context(self.tmp, "Other Show"), "LoadProject"),
            ("media template", lambda: s._capture_media_template(
                FakeResolve(None), s.get_resolve().GetProjectManager(), {"media_path": self.drp}), "CreateProject"),
        ]


class NothingUnsavedIsLostTest(_Base):
    def each(self, build, check):
        for label, call, method in self.leaving_calls():
            with self.subTest(tool=label), mock.patch.dict(os.environ, {"DRP_MEDIA_TEMPLATE_DIR": self.tmp}):
                pm = build()
                check(pm, self.run_with(pm, call), method)

    def refused(self, pm, result, method):
        self.assertTrue(_failed(result), result)
        self.assertEqual(pm.lost, [])
        self.assertEqual(pm.deleted, [])
        self.assertNotIn(method, pm.log, "Resolve was asked to leave the project")

    def test_unsaved_changes_are_saved_before_leaving(self):
        def check(pm, result, method):
            self.assertIn(method, pm.log, result)
            self.assertLess(pm.log.index("SaveProject"), pm.log.index(method))
            self.assertEqual(pm.lost, [])
        self.each(FakeProjectManager, check)

    def test_a_save_that_fails_keeps_the_project_open(self):
        for answer in (False, None, RuntimeError("gone")):
            def build():
                pm = FakeProjectManager()
                pm.fail["SaveProject"] = answer
                return pm
            with self.subTest(answer=answer):
                self.each(build, self.refused)

    def test_a_never_saved_project_with_content_is_kept(self):
        def check(pm, result, method):
            if pm.deleted or "delete" in str(result):
                return  # deleting another project leaves this one open
            self.refused(pm, result, method)
            self.assertNotIn("SaveProject", pm.log, "that save blocks forever in a headless Resolve")
        self.each(lambda: FakeProjectManager(UNTITLED), check)

    def test_a_project_that_cannot_be_read_is_not_left(self):
        for key, answer in (("GetCurrentProject", RuntimeError("gone")), ("Project.GetName", None),
                            ("Project.GetUniqueId", None)):
            def build():
                pm = FakeProjectManager()
                pm.fail[key] = answer
                return pm
            with self.subTest(fails=key):
                self.each(build, self.refused)

    def test_no_project_and_no_database_is_a_failed_read_not_an_empty_session(self):
        def build():
            pm = FakeProjectManager()
            pm.fail.update(GetCurrentProject=None, GetCurrentDatabase=None)
            return pm
        self.each(build, self.refused)

    def test_one_missing_answer_is_read_again(self):
        def build():
            pm = FakeProjectManager()
            pm.fail["GetCurrentProject"] = [None]
            return pm
        self.each(build, lambda pm, result, method: self.assertEqual(pm.lost, []))

    def test_a_render_in_progress_is_not_left(self):
        for answer in (True, None, RuntimeError("gone")):
            def build():
                pm = FakeProjectManager()
                pm.fail["Project.IsRenderingInProgress"] = answer
                return pm
            with self.subTest(answer=answer):
                self.each(build, self.refused)


class SwitchReadbackTest(_Base):
    def test_a_switch_that_did_not_happen_is_not_a_success(self):
        """Resolve returns the project, but the old one is still the open one."""
        for label, call, method in self.leaving_calls():
            if method not in ("CreateProject", "LoadProject", "CreateCloudProject", "LoadCloudProject"):
                continue
            with self.subTest(tool=label), mock.patch.dict(os.environ, {"DRP_MEDIA_TEMPLATE_DIR": self.tmp}):
                pm = FakeProjectManager()
                pm.fail[method] = FakeProject(pm, "Other Show", "id-Other Show")
                self.assertTrue(_failed(self.run_with(pm, call)))
                self.assertEqual(pm.open.name, "Client Show")

    def test_the_database_is_read_back(self):
        pm = FakeProjectManager()
        pm.fail["SetCurrentDatabase"] = True
        result = self.run_with(pm, lambda: s.project_manager_database(
            "set_current", {"db_info": {"DbType": "Disk", "DbName": "Other"}}))
        self.assertTrue(_failed(result), result)

    def test_normal_switches_work(self):
        for call, name in (
            (lambda: s.project_manager("load", {"name": "Other Show"}), "Other Show"),
            (lambda: s.project_manager("create", {"name": "New"}), "New"),
            (lambda: granular.open_project("Other Show"), "Other Show"),
            (lambda: granular.create_project("New"), "New"),
        ):
            for start in ("Client Show", UNTITLED, None):
                with self.subTest(name=name, start=start):
                    pm = FakeProjectManager(start, dirty=start != UNTITLED)
                    result = self.run_with(pm, call)
                    self.assertFalse(_failed(result), result)
                    self.assertEqual(pm.open.name, name)
                    self.assertEqual(pm.lost, [])

    def test_the_reply_says_which_project_was_saved(self):
        pm = FakeProjectManager()
        result = self.run_with(pm, lambda: s.project_manager("load", {"name": "Other Show"}))
        self.assertEqual(result["saved_project"], "Client Show")

    def test_a_normal_load_costs_a_fixed_number_of_calls(self):
        pm = FakeProjectManager()
        self.run_with(pm, lambda: self.assertTrue(s.project_switch.switch_project(
            pm, lambda: pm.LoadProject("Other Show"), "load 'Other Show'", name="Other Show").ok))
        self.assertEqual(sum(pm.calls.values()), 10, dict(pm.calls))

    def test_folder_moves_report_a_project_that_changed(self):
        pm = FakeProjectManager()
        result = self.run_with(pm, lambda: s.project_manager_folders("open", {"name": "Reels"}))
        self.assertFalse(_failed(result), result)
        self.assertEqual(pm.calls["SaveProject"], 0, "moving between folders closes nothing")
        for call in (lambda: s.project_manager_folders("goto_root"), lambda: s.project_manager_folders("goto_parent"),
                     granular.goto_root_project_folder, granular.goto_parent_project_folder,
                     lambda: granular.open_project_folder("Reels")):
            pm = FakeProjectManager()
            other = FakeProject(pm, "Other Show", "id-Other Show")
            pm.fail["GetCurrentProject"] = [OK, other]
            self.assertTrue(_failed(self.run_with(pm, call)))


class DeleteTest(_Base):
    def test_one_failed_read_does_not_close_and_delete_the_open_project(self):
        """The refusal read the open project, the helper read it again and closed it."""
        for answer in (None, RuntimeError("gone")):
            for call in (
                lambda: s.project_manager("delete", {"name": "Client Show"}),
                lambda: s.project_manager("safe_project_delete", {"name": "Client Show", "allow_non_mcp_name": True}),
                lambda: granular.delete_project("Client Show"),
            ):
                with self.subTest(answer=answer):
                    pm = FakeProjectManager()
                    pm.fail["GetCurrentProject"] = [answer]
                    self.assertTrue(_failed(self.run_with(pm, call)))
                    self.assertEqual((pm.lost, pm.deleted, pm.calls["CloseProject"]), ([], [], 0))

    def test_the_granular_delete_refuses_the_open_project(self):
        pm = FakeProjectManager()
        self.assertTrue(_failed(self.run_with(pm, lambda: granular.delete_project("Client Show"))))
        self.assertEqual((pm.lost, pm.deleted, pm.open.name), ([], [], "Client Show"))

    def test_a_delete_that_fails_after_the_close_lost_nothing(self):
        pm = FakeProjectManager()
        pm.fail["DeleteProject"] = False
        self.assertTrue(_failed(self.run_with(pm, lambda: s.project_manager(
            "delete", {"name": "Client Show", "close_current": True}))))
        self.assertEqual(pm.lost, [])

    def test_a_close_that_fails_deletes_nothing(self):
        for answer in (False, None, RuntimeError("gone")):
            with self.subTest(answer=answer):
                pm = FakeProjectManager()
                pm.fail["CloseProject"] = answer
                result = project_cleanup.delete_project_safely(pm, "Client Show", close_current=True)
                self.assertFalse(result["success"])
                self.assertEqual(pm.calls["DeleteProject"], 0)

    def test_the_documented_discard_flag_still_discards(self):
        pm = FakeProjectManager()
        pm.fail["SaveProject"] = False
        result = self.run_with(pm, lambda: s.project_manager("safe_project_delete", {
            "name": "Client Show", "allow_non_mcp_name": True, "close_current": True, "save_current": False}))
        self.assertFalse(_failed(result), result)
        self.assertEqual(pm.deleted, ["Client Show"])

    def test_deletes_that_should_work(self):
        for call, name in (
            (lambda: s.project_manager("delete", {"name": "Other Show"}), "Other Show"),
            (lambda: granular.delete_project("Other Show"), "Other Show"),
            (lambda: s.project_manager("delete", {"name": "Client Show", "close_current": True}), "Client Show"),
            (lambda: granular.delete_project("Client Show", close_current=True), "Client Show"),
        ):
            pm = FakeProjectManager()
            result = self.run_with(pm, call)
            self.assertFalse(_failed(result), result)
            self.assertEqual(pm.deleted, [name])


class SpecWritesOnlyToItsProjectTest(_Base):
    SPEC = {"project": "Other Show", "settings": {"timelineFrameRate": "25", "colorScienceMode": "acescct"}}

    def apply(self, pm, **params):
        return self.run_with(pm, lambda: s.project_manager("apply_spec", {"spec": self.SPEC, **params}))

    def writes(self, pm):
        return [entry for entry in pm.log if entry.startswith("write:")]

    def test_each_failed_step_writes_nothing_to_the_open_project(self):
        steps = {
            "GetCurrentProject": RuntimeError("gone"), "Project.IsRenderingInProgress": True,
            "SaveProject": False, "LoadProject": None, "Project.GetUniqueId": None,
        }
        for key, answer in steps.items():
            for keep_going in (False, True):
                with self.subTest(fails=key, continue_on_error=keep_going):
                    pm = FakeProjectManager()
                    pm.fail[key] = answer
                    self.assertTrue(_failed(self.apply(pm, continue_on_error=keep_going)))
                    self.assertEqual(self.writes(pm), [])
                    self.assertEqual(pm.lost, [])

    def test_a_project_switched_away_by_hand_stops_the_writes(self):
        for keep_going in (False, True):
            with self.subTest(continue_on_error=keep_going):
                pm = FakeProjectManager("Other Show", ("Client Show",))
                target, other = pm.open, pm.saved["Client Show"]
                write = target.SetSetting

                def then_the_user_switches(key, value):
                    pm.open = other
                    return write(key, value)

                target.SetSetting = then_the_user_switches
                self.assertTrue(_failed(self.apply(pm, continue_on_error=keep_going)))
                self.assertEqual(self.writes(pm), ["write:Other Show"])

    def test_the_spec_is_compared_with_its_own_project(self):
        """The open project already has every value, so nothing used to be written."""
        pm = FakeProjectManager()
        pm.open.settings = dict(self.SPEC["settings"])
        plan = self.run_with(pm, lambda: s.project_manager("plan_spec", {"spec": self.SPEC}))
        self.assertEqual([a["op"] for a in plan["actions"] if "setting:" in a["target"]], ["set", "set"], plan)
        self.assertIn("not open", plan["note"])
        result = self.apply(pm)
        self.assertFalse(_failed(result), result)
        self.assertEqual(pm.saved["Other Show"].settings["timelineFrameRate"], "25")

    def test_a_spec_that_already_matches_is_left_alone(self):
        pm = FakeProjectManager()
        pm.saved["Other Show"].settings = {k: v for k, v in project_spec.effective_settings(
            project_spec.spec_from_dict(self.SPEC)).items()}
        self.assertFalse(_failed(self.apply(pm)))
        self.assertEqual(self.writes(pm), [])


class RestoreStateTest(_Base):
    def restore(self, pm, state):
        s._RESOLVE_STATE_SNAPSHOTS["tok"] = state
        self.addCleanup(s._RESOLVE_STATE_SNAPSHOTS.pop, "tok", None)
        return self.run_with(pm, lambda: s._resolve_restore_state({"state_token": "tok"}))

    def test_a_snapshot_of_another_project_is_not_restored(self):
        pm = FakeProjectManager()
        result = self.restore(pm, {"project_id": "id-Other Show", "project_name": "Other Show", "page": "edit"})
        self.assertIn("error", result)

    def test_a_part_that_did_not_come_back_is_not_a_success(self):
        pm = FakeProjectManager()
        pm.open.GetTimelineByIndex = lambda i: None
        result = self.restore(pm, {"project_id": "id-Client Show", "page": "edit", "current_timeline_id": "tl-1"})
        self.assertFalse(result["success"])

    def test_a_full_restore_is_a_success(self):
        pm = FakeProjectManager()
        saved = self.run_with(pm, s._resolve_save_state)
        self.assertEqual(saved["project_id"], "id-Client Show")
        self.assertTrue(self.run_with(pm, lambda: s._resolve_restore_state(
            {"state_token": saved["state_token"]}))["success"])


class MediaTemplateTest(_Base):
    def capture(self, pm, body=None):
        with mock.patch.dict(os.environ, {"DRP_MEDIA_TEMPLATE_DIR": self.tmp}), \
                mock.patch.object(s, "_read_native_media_template",
                                  side_effect=body or (lambda *a, **k: s._ok(cache_path="c.json"))):
            return s._capture_media_template(FakeResolve(pm), pm, {"media_path": self.drp})

    def test_the_users_project_is_open_again_afterwards(self):
        pm = FakeProjectManager()
        result = self.capture(pm)
        self.assertTrue(result["success"], result)
        self.assertEqual((pm.open.name, pm.lost), ("Client Show", []))
        self.assertEqual(len(pm.deleted), 1)

    def test_a_project_that_did_not_reopen_is_reported(self):
        pm = FakeProjectManager()
        pm.fail["LoadProject"] = False
        result = self.capture(pm)
        self.assertEqual(result["error"]["code"], "PROJECT_NOT_REOPENED", result)
        self.assertIn("Client Show", result["error"]["message"])

    def test_a_project_that_could_not_be_reopened_is_not_left(self):
        pm = FakeProjectManager()
        pm.fail["GetProjectListInCurrentFolder"] = ["Other Show"]
        self.assertIn("error", self.capture(pm))
        self.assertEqual(pm.calls["CreateProject"], 0)


class SmallGuardsTest(_Base):
    def test_assigning_a_colour_group_without_a_project_is_an_error(self):
        from src.granular import timeline_item
        pm = FakeProjectManager(None)
        item = mock.Mock()
        with mock.patch.object(timeline_item, "_get_timeline_item", return_value=(item, None)), \
                mock.patch.object(timeline_item, "resolve", FakeResolve(pm)):
            self.assertIn("No project", timeline_item.ti_assign_to_color_group("Look")["error"])
        item.AssignToColorGroup.assert_not_called()

    def test_safe_mode_covers_closing_a_project_on_the_granular_server(self):
        from src.utils.destructive_hook import GRANULAR_RISK_BY_VERB
        self.assertEqual(GRANULAR_RISK_BY_VERB["close"], "high")


#: Every method that leaves the open project, moves the Project Manager or ends Resolve.
SWITCHING = {
    "CreateProject", "LoadProject", "CloseProject", "DeleteProject", "ImportProject", "RestoreProject",
    "SetCurrentDatabase", "CreateCloudProject", "LoadCloudProject", "ImportCloudProject", "RestoreCloudProject",
    "OpenFolder", "GotoRootFolder", "GotoParentFolder", "Quit",
}
#: Functions that check the open project around the call they are handed.
GUARDED_BY = {"switch_project", "add_project", "switch_database", "change_folder"}

#: (file, method): why this one may call Resolve itself.
DIRECT = {
    ("utils/project_switch.py", "CloseProject"): "the guarded close itself",
    ("utils/project_switch.py", "SetCurrentDatabase"): "the guarded database switch itself",
    ("utils/project_cleanup.py", "CloseProject"): "closes only the id its caller agreed to",
    ("utils/project_cleanup.py", "LoadProject"): "reopens the user's project after a disposable one",
    ("utils/project_cleanup.py", "DeleteProject"): "the delete itself, never of the open project",
    ("utils/app_control.py", "Quit"): "the guarded quit itself",
    ("utils/disposable_project.py", "*"): "live scripts only; it makes the same checks",
    ("utils/probe_catalogue.py", "*"): "live probes only; each call is what is being measured",
    ("analysis_dashboard.py", "OpenFolder"): "lists projects folder by folder, then goes back",
    ("analysis_dashboard.py", "GotoRootFolder"): "lists projects folder by folder, then goes back",
    ("analysis_dashboard.py", "GotoParentFolder"): "lists projects folder by folder, then goes back",
}


def unguarded_calls(source):
    tree = ast.parse(source)
    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in GUARDED_BY:
            for argument in node.args:
                if isinstance(argument, ast.Lambda):
                    guarded.update(ast.walk(argument))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or node in guarded:
            continue
        name = getattr(node.func, "attr", None)
        if name in SWITCHING:
            found.append((node.lineno, name))
        elif name == "SaveProject" and "proj" in ast.unparse(node.func.value).lower().split(".")[-1]:
            found.append((node.lineno, "SaveProject"))
        elif getattr(node.func, "id", "") in ("getattr", "_safe_call") or name == "_safe_call":
            found += [(node.lineno, a.value) for a in node.args
                      if isinstance(a, ast.Constant) and a.value in SWITCHING]
    return found


class OneWayToLeaveAProjectTest(unittest.TestCase):
    def test_no_code_leaves_a_project_by_itself(self):
        problems, used = [], set()
        for path in sorted(SRC.rglob("*.py")):
            rel = path.relative_to(SRC).as_posix()
            for line, method in unguarded_calls(path.read_text(encoding="utf-8")):
                key = next((k for k in ((rel, method), (rel, "*")) if k in DIRECT), None)
                if key:
                    used.add(key)
                else:
                    problems.append(f"src/{rel}:{line} {method}")
        self.assertEqual(problems, [], "go through src/utils/project_switch.py")
        self.assertEqual(set(DIRECT) - used, set(), "these exceptions are no longer needed")

    def test_it_catches_each_shape(self):
        for source in ("pm.LoadProject(n)", "_safe_call(pm, 'LoadProject', n)", "getattr(pm, 'CloseProject')(p)",
                       "r.Quit()", "project.SaveProject()", "f(lambda: pm.CreateProject(n))"):
            with self.subTest(source=source):
                self.assertEqual(len(unguarded_calls(source)), 1)

    def test_it_allows_the_guarded_shape(self):
        for source in ("switch_project(pm, lambda: pm.LoadProject(n), 'load')", "pm.SaveProject()",
                       "project_switch.add_project(pm, lambda: pm.ImportProject(p), 'import')"):
            with self.subTest(source=source):
                self.assertEqual(unguarded_calls(source), [])


if __name__ == "__main__":
    unittest.main()
