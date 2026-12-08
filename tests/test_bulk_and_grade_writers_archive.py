"""Bulk item, grade and Fusion writers archive the timeline and leave a brain_edits row.

`timeline.apply_look_to_items` copies a grade across every item it names, and
`bulk_match_to_hero`, `safe_copy_grade` and `safe_apply_drx` replace grades
wholesale; none was registered, so no version was archived before them, no
brain_edits row recorded them, and safe mode never saw them. Fusion input and
graph writes, keyframe edits and the bulk property/title writers were in the
same backlog.

These drive the real hook against a mock project whose archive works.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from src.utils import brain_edits, destructive_hook, timeline_brain_db, timeline_versioning
from src.utils.execution_lifecycle import classify_operation_risk
from tests.test_timeline_versioning import _MockProject, _MockTimeline


class _Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bulk_writers_")
        self.project_root = os.path.join(self.tmp, "project")
        os.makedirs(self.project_root, exist_ok=True)
        self.timeline = _MockTimeline("Edit")
        self.project = _MockProject(self.timeline)
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
                      destructive_hook._PREFERENCE_PROVIDER)
        destructive_hook.register_preference_provider(lambda key: {
            "destructive.audit_log": True,
            "destructive.audit_log_path": os.path.join(self.tmp, "audit.jsonl"),
        }.get(key))
        destructive_hook.register_project_root_provider(
            lambda: (None, self.project, self.project_root, "Proj"))
        destructive_hook.register_pending_confirm_check(lambda *a: False)

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
         destructive_hook._PREFERENCE_PROVIDER) = self.saved
        timeline_brain_db.reset_for_test(self.project_root)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tool(self, name: str, calls: list):
        @destructive_hook.destructive_op(name)
        def fake(action: str, params=None):
            calls.append(action)
            return {"success": True}
        return fake

    def _archives(self) -> int:
        return len(timeline_versioning.list_timeline_versions(
            project_root=self.project_root, timeline_name="Edit"))

    def _edits(self) -> int:
        return len(brain_edits.get_brain_edit_history(project_root=self.project_root))


class BulkGradeWriterTest(_Fixture):
    def test_one_bulk_grade_call_archives_once_and_logs_one_edit(self) -> None:
        calls: list = []
        result = self._tool("timeline", calls)(
            "apply_look_to_items", {"analysis_run_id": "run_a", "acknowledge_trap": True})
        self.assertTrue(result.get("success"), result)
        self.assertEqual(calls, ["apply_look_to_items"])
        self.assertEqual(self._archives(), 1)
        self.assertEqual(self._edits(), 1)

    def test_twice_in_one_run_archives_once(self) -> None:
        calls: list = []
        tool = self._tool("timeline_item_color", calls)
        tool("safe_copy_grade", {"analysis_run_id": "run_b"})
        tool("safe_copy_grade", {"analysis_run_id": "run_b"})
        self.assertEqual(self._archives(), 1)
        self.assertEqual(self._edits(), 2)

    def test_fusion_input_write_archives(self) -> None:
        calls: list = []
        self._tool("fusion_comp", calls)("set_input", {"analysis_run_id": "run_c"})
        self.assertEqual(self._archives(), 1)
        self.assertEqual(self._edits(), 1)

    def test_lut_export_does_not_archive(self) -> None:
        """Control: exporting a LUT changes nothing in the timeline."""
        calls: list = []
        tool = self._tool("timeline_item_color", calls)
        tool("export_lut", {"analysis_run_id": "run_d"})
        tool("safe_export_lut", {"analysis_run_id": "run_d"})
        self.assertEqual(calls, ["export_lut", "safe_export_lut"])
        self.assertEqual(self._archives(), 0)

    def test_propose_grade_only_writes_when_executed(self) -> None:
        calls: list = []
        tool = self._tool("timeline_item_color", calls)
        plan = tool("propose_grade", {"analysis_run_id": "run_e"})
        self.assertNotIn("security", plan)
        self.assertEqual(self._archives(), 0)
        tool("propose_grade", {"analysis_run_id": "run_e", "execute": True})
        self.assertEqual(self._archives(), 1)


class RatingsTest(unittest.TestCase):
    EXPECTED = {
        ("timeline", "apply_look_to_items"): "high",
        ("timeline_item_color", "bulk_match_to_hero"): "high",
        ("timeline_item_color", "safe_apply_drx"): "high",
        ("timeline_item_color", "safe_copy_grade"): "high",
        ("timeline", "bulk_set_item_properties"): "medium",
        ("timeline", "bulk_set_title_text"): "medium",
        ("timeline_item_color", "safe_set_cdl"): "medium",
        ("timeline_item_color", "grade_version_restore"): "medium",
        ("fusion_comp", "set_input"): "medium",
        ("fusion_comp", "add_tool"): "low",
        ("timeline_item", "add_keyframe"): "low",
    }

    def test_ratings(self) -> None:
        for (tool, action), level in self.EXPECTED.items():
            with self.subTest(action=f"{tool}.{action}"):
                risk = classify_operation_risk(tool, action, {})
                self.assertTrue(risk.recognised)
                self.assertEqual(risk.level.value, level)
                self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])

    def test_propose_grade_plan_is_read_only(self) -> None:
        plan = classify_operation_risk("timeline_item_color", "propose_grade", {})
        self.assertFalse(plan.destructive)
        run = classify_operation_risk("timeline_item_color", "propose_grade", {"execute": True})
        self.assertEqual(run.level.value, "high")


if __name__ == "__main__":
    unittest.main()
