"""The unrated write backlog is empty, and the last entries were rated by effect.

The ratchet froze 140 write-style actions that had no risk rating and no
registry entry. The last of them are rated here: navigation (what is current
or shown) as LOW and not a write, so safe mode never blocks it and nothing is
archived; the rest as LOW/MEDIUM/HIGH writes that every gate sees.
`project_settings.insert_audio` writes into the current timeline from a
non-timeline tool, so it archives that timeline like `append_to_timeline`.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from src.utils import destructive_hook, timeline_brain_db, timeline_versioning
from src.utils.execution_lifecycle import classify_operation_risk
from tests import test_write_enforcement_ratchet as ratchet
from tests.test_timeline_versioning import _MockProject, _MockTimeline


class BacklogClosedTest(unittest.TestCase):
    def test_backlog_is_empty(self) -> None:
        self.assertEqual(ratchet.UNRATED_WRITE_BACKLOG, frozenset())

    def test_navigation_is_low_and_not_a_write(self) -> None:
        for tool, action in (("timeline", "set_current"), ("timeline_markers", "set_current_timecode"),
                             ("media_pool", "set_current_folder"), ("resolve_control", "restore_state"),
                             ("project_manager_folders", "open")):
            with self.subTest(action=f"{tool}.{action}"):
                risk = classify_operation_risk(tool, action, {})
                self.assertTrue(risk.recognised)
                self.assertEqual(risk.level.value, "low")
                self.assertFalse(risk.destructive)
                self.assertNotIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL.get(tool, ()))

    def test_selected_ratings(self) -> None:
        expected = {
            ("timeline_markers", "clear_annotations_by_scope"): "high",
            ("project_manager", "load"): "medium",
            ("project_manager", "create"): "medium",
            ("project_settings", "insert_audio"): "medium",
            ("render", "set_settings"): "medium",
            ("media_pool_item", "set_metadata"): "medium",
            ("media_pool", "import_media"): "low",
            ("media_pool_item", "set_clip_color"): "low",
            ("timeline", "set_name"): "low",
        }
        for (tool, action), level in expected.items():
            with self.subTest(action=f"{tool}.{action}"):
                self.assertEqual(classify_operation_risk(tool, action, {}).level.value, level)
                self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])


class _Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="backlog_closed_")
        self.project_root = os.path.join(self.tmp, "project")
        os.makedirs(self.project_root, exist_ok=True)
        self.project = _MockProject(_MockTimeline("Edit"))
        self.audit = os.path.join(self.tmp, "audit.jsonl")
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
                      destructive_hook._PREFERENCE_PROVIDER)
        self._prefs(safe_mode=False)
        destructive_hook.register_project_root_provider(
            lambda: (None, self.project, self.project_root, "Proj"))
        destructive_hook.register_pending_confirm_check(lambda *a: False)

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
         destructive_hook._PREFERENCE_PROVIDER) = self.saved
        timeline_brain_db.reset_for_test(self.project_root)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prefs(self, *, safe_mode: bool) -> None:
        values = {"destructive.safe_mode": safe_mode, "destructive.audit_log": True,
                  "destructive.audit_log_path": self.audit}
        destructive_hook.register_preference_provider(values.get)

    def _tool(self, name: str, calls: list):
        @destructive_hook.destructive_op(name)
        def fake(action: str, params=None):
            calls.append(action)
            return {"success": True}
        return fake

    def _archives(self) -> int:
        return len(timeline_versioning.list_timeline_versions(
            project_root=self.project_root, timeline_name="Edit"))


class GateBehaviourTest(_Fixture):
    def test_set_current_is_allowed_under_safe_mode_and_archives_nothing(self) -> None:
        self._prefs(safe_mode=True)
        calls: list = []
        result = self._tool("timeline", calls)("set_current", {"timeline_id": "x"})
        self.assertEqual(calls, ["set_current"])
        self.assertNotIn("security", result)
        self.assertEqual(self._archives(), 0)

    def test_insert_audio_archives_the_timeline(self) -> None:
        calls: list = []
        self._tool("project_settings", calls)("insert_audio", {"analysis_run_id": "run_a",
                                                               "media_path": "/a.wav"})
        self.assertEqual(calls, ["insert_audio"])
        self.assertEqual(self._archives(), 1)

    def test_other_project_settings_writes_do_not_archive(self) -> None:
        """Control: a project setting is not a timeline edit."""
        calls: list = []
        result = self._tool("project_settings", calls)("set_setting", {"analysis_run_id": "run_b"})
        self.assertEqual(result["_versioning"]["skipped_reason"], "not_a_timeline_mutation")
        self.assertEqual(self._archives(), 0)

    def test_safe_mode_blocks_clearing_annotations(self) -> None:
        self._prefs(safe_mode=True)
        calls: list = []
        result = self._tool("timeline_markers", calls)("clear_annotations_by_scope", {"scope": "all"})
        self.assertEqual(calls, [])
        self.assertFalse(result.get("success"), result)
        with open(self.audit, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(any(r.get("status") == "blocked" for r in rows), rows)


if __name__ == "__main__":
    unittest.main()
