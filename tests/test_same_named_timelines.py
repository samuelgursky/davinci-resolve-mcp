"""Resolve lets several timelines share one name, so a name alone may not say which is meant.

A call that changes something, or plans a change, refuses such a name and lists the ids. A
call that only reads may take the first, and then says that there were several.
"""

from __future__ import annotations

import ast
import pathlib
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from src import server
from src.utils import project_properties, project_spec, timeline_brain_db
from tests.fake_resolve import FakeResolve

PLANS = ("plan_tighten", "plan_silence_ripple", "plan_prebalance", "plan_dead_space_markers", "plan_swap")
AUDITS = ("rule_of_six_audit", "split_edit_audit", "setup_sheet", "conform_lint")


class SameNamedTimelines(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="same-name-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(timeline_brain_db.close_all)
        self.resolve = FakeResolve()
        self.pm = self.resolve.GetProjectManager()
        self.proj = self.pm.GetCurrentProject()
        self.other = self.proj.add_timeline("Other", uid="uid-other")
        self.first = self.proj.add_timeline("Twin", uid="uid-1")
        self.second = self.proj.add_timeline("Twin", uid="uid-2")
        self.proj.SetCurrentTimeline(self.other)
        for timeline in (self.other, self.first):
            clip = self.proj.root.add_clip("shot.mov", "/media/shot.mov")
            for kind in ("video", "audio"):
                timeline.add_item("shot", 86400, 48, kind=kind, clip=clip)
        for patch in (
            mock.patch.object(server, "_check", return_value=(self.pm, self.proj, None)),
            mock.patch.object(server, "get_resolve", return_value=self.resolve),
            mock.patch.object(server, "_destructive_versioning_provider",
                              return_value=(self.resolve, self.proj, self.root, "P")),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def refused(self, result) -> None:
        self.assertEqual(result["error"]["code"], "TIMELINE_NAME_AMBIGUOUS", result)
        self.assertEqual(result["error"]["state"]["ids"], ["uid-1", "uid-2"])

    def test_plans_refuse_and_list_the_ids(self) -> None:
        for action in PLANS:
            with self.subTest(action):
                self.refused(server.edit_engine(action, {"timeline_name": "Twin", "timeline_start_frame": 0}))
        with self.subTest("plan_reference_match"):
            self.refused(server.edit_engine(
                "plan_reference_match", {"timeline_name": "Twin", "reference_media": "ref.png"}))
        with self.subTest("picture_lock"):
            self.refused(server.edit_engine("journal", {"op": "picture_lock", "timeline_name": "Twin"}))

    def test_an_id_or_a_name_only_one_timeline_has_still_works(self) -> None:
        for selector, name in (({"timeline_id": "uid-2", "timeline_name": "Twin"}, "Twin"),
                               ({"timeline_id": "uid-2"}, "Twin"), ({"timeline_name": "Other"}, "Other")):
            with self.subTest(selector):
                result = server.edit_engine("journal", {"op": "picture_lock", **selector})
                self.assertTrue(result["success"], result)
                self.assertEqual(result["timeline_name"], name)

    def test_an_id_that_is_gone_or_has_another_name_is_refused(self) -> None:
        gone = server.edit_engine("journal", {"op": "picture_lock", "timeline_id": "nope", "timeline_name": "Other"})
        self.assertEqual(gone["error"]["code"], "TIMELINE_NOT_FOUND")
        other = server.edit_engine("journal", {"op": "picture_lock", "timeline_id": "uid-1", "timeline_name": "Other"})
        self.assertEqual(other["error"]["code"], "TIMELINE_SELECTOR_MISMATCH")

    def test_the_id_picks_that_timeline_and_not_the_first(self) -> None:
        self.second.add_item("only on the second", 86400, 48)
        with mock.patch.object(server, "_edit_engine_collect_items", wraps=server._edit_engine_collect_items) as read:
            server.edit_engine("journal", {"op": "picture_lock", "timeline_id": "uid-2"})
        self.assertIs(read.call_args.args[0], self.second)

    def test_audits_read_the_first_and_say_so(self) -> None:
        for action in AUDITS:
            with self.subTest(action):
                result = server.edit_engine(action, {"timeline_name": "Twin"})
                self.assertTrue(result.get("success"), result)
                said = " ".join(str(w) for w in result.get("warnings") or [])
                self.assertIn("2 timelines are named 'Twin'", said)
                self.assertIn("uid-1", said)
                self.assertIn("uid-2", said)
                clear = server.edit_engine(action, {"timeline_name": "Other"})
                self.assertNotIn("timelines are named", str(clear))

    def test_set_current_refuses_and_leaves_the_current_timeline(self) -> None:
        self.refused(server.timeline("set_current", {"name": "Twin"}))
        self.assertIs(self.proj.GetCurrentTimeline(), self.other)
        self.assertTrue(server.timeline("set_current", {"id": "uid-2", "name": "Twin"})["success"])
        self.assertIs(self.proj.GetCurrentTimeline(), self.second)

    def test_reusing_a_timeline_by_name_refuses(self) -> None:
        self.refused(server._resolve_timeline_create_policy(self.proj, {"name": "Twin", "if_exists": "reuse"})[2])
        reused = server._resolve_timeline_create_policy(self.proj, {"name": "Other", "if_exists": "reuse"})[2]
        self.assertEqual(reused["id"], "uid-other")

    def test_a_stored_plan_without_its_timeline_does_not_pick_one_by_name(self) -> None:
        tl, err = server._edit_executor_mod.plan_timeline(
            server, self.proj, {"timeline_name": "Twin"}, {"allow_stale": True})
        self.assertIsNone(tl)
        self.refused(err)
        tl, err = server._edit_executor_mod.plan_timeline(
            server, self.proj, {"timeline_name": "Other"}, {"allow_stale": True})
        self.assertIsNone(err)
        self.assertIs(tl, self.other)

    def test_a_spec_does_not_write_to_one_of_several(self) -> None:
        executor = server._SpecLiveExecutor(self.resolve, self.pm, SimpleNamespace(project="P", bins=None))
        with mock.patch.object(server.project_switch, "is_open", return_value=True):
            for call in (lambda name: executor.ensure_timeline(name, 25.0),
                         lambda name: executor.set_timeline_setting(name, "k", "v"),
                         lambda name: executor.add_marker(name, {"frame": 1, "name": "m"})):
                with self.assertRaises(project_spec.SpecError) as refusal:
                    call("Twin")
                self.assertEqual(refusal.exception.state["ids"], ["uid-1", "uid-2"])
            self.assertEqual((self.first.markers, self.first.settings.get("k")), ({}, None))
            self.assertTrue(executor.set_timeline_setting("Other", "k", "v"))

    def test_project_info_marks_only_the_open_timeline_as_current(self) -> None:
        self.proj.SetCurrentTimeline(self.second)
        with mock.patch.object(project_properties, "get_project_metadata", return_value={}), \
             mock.patch.object(project_properties, "get_all_project_properties", return_value={}):
            rows = project_properties.get_project_info(self.proj)["timelines"]
        self.assertEqual([row["isCurrent"] for row in rows], [False, False, False, True])


#: Functions that may look only for the first match: they ask whether the name is taken, or
#: check for a second timeline themselves.
FIRST_MATCH_ALLOWED = {"_find_timeline_by_name", "_resolve_timeline_create_policy", "_named_timeline"}


def first_match_lookups(tree: ast.AST) -> list:
    """Functions that call the first-match lookup, or stop a loop over the timelines at a name."""
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "_find_timeline_by_name":
                    found.append((function.name, node.lineno))
            if isinstance(node, ast.For):
                text = ast.unparse(node)
                stops = any(isinstance(inner, (ast.Break, ast.Return)) for inner in ast.walk(node))
                if "GetTimelineByIndex" in text and stops and any(
                        isinstance(inner, ast.Compare) and "GetName()" in ast.unparse(inner)
                        and isinstance(inner.ops[0], ast.Eq) for inner in ast.walk(node)):
                    found.append((function.name, node.lineno))
    return found


class NoFirstMatchLookup(unittest.TestCase):
    def test_source_does_not_take_the_first_timeline_of_a_name(self) -> None:
        src = pathlib.Path(server.__file__).parent
        offenders = []
        for path in sorted(src.rglob("*.py")):
            for name, line in first_match_lookups(ast.parse(path.read_text(encoding="utf-8"))):
                if name not in FIRST_MATCH_ALLOWED:
                    offenders.append(f"{path.relative_to(src)}:{line} {name}")
        self.assertEqual(offenders, [], "Use _named_timeline, which refuses a name several timelines have.")

    def test_the_check_sees_both_shapes(self) -> None:
        bad = ("def a(p):\n    return _find_timeline_by_name(p, 'x')[0]\n"
               "def b(p):\n    for i in range(9):\n        t = p.GetTimelineByIndex(i)\n"
               "        if t and t.GetName() == 'x':\n            return t\n")
        good = ("def c(p):\n    for i in range(9):\n        t = p.GetTimelineByIndex(i)\n"
                "        if t.GetName() == 'x':\n            rows.append(t)\n")
        self.assertEqual([name for name, _ in first_match_lookups(ast.parse(bad))], ["a", "b"])
        self.assertEqual(first_match_lookups(ast.parse(good)), [])


if __name__ == "__main__":
    unittest.main()
