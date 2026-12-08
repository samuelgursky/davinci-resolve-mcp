"""`media_pool.append_to_timeline` archives the timeline it edits.

Every `media_pool` write took the pool-change path: a `media_pool_changes` row
and no timeline archive. That is right for imports, bins and clip moves, but
`append_to_timeline` writes onto the current timeline, so an append changed the
cut with no version to roll back to and no brain_edits row. It now archives the
timeline like a timeline tool's write; the other pool writes are unchanged.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from src.utils import (brain_edits, destructive_hook, media_pool_changes, timeline_brain_db,
                       timeline_versioning)
from tests.test_timeline_versioning import _MockProject, _MockTimeline


class AppendArchivesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="append_archives_")
        self.project_root = os.path.join(self.tmp, "project")
        os.makedirs(self.project_root, exist_ok=True)
        self.project = _MockProject(_MockTimeline("Edit"))
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
                      destructive_hook._PREFERENCE_PROVIDER)
        destructive_hook.register_preference_provider(lambda key: {
            "destructive.audit_log": True,
            "destructive.audit_log_path": os.path.join(self.tmp, "audit.jsonl"),
        }.get(key))
        destructive_hook.register_project_root_provider(
            lambda: (None, self.project, self.project_root, "Proj"))
        destructive_hook.register_pending_confirm_check(lambda *a: False)
        self.calls: list = []

        @destructive_hook.destructive_op("media_pool")
        def fake_media_pool(action: str, params=None):
            self.calls.append(action)
            return {"success": True}
        self.tool = fake_media_pool

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PENDING_CONFIRM_CHECK,
         destructive_hook._PREFERENCE_PROVIDER) = self.saved
        timeline_brain_db.reset_for_test(self.project_root)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _archives(self) -> int:
        return len(timeline_versioning.list_timeline_versions(
            project_root=self.project_root, timeline_name="Edit"))

    def _pool_rows(self) -> list:
        return media_pool_changes.get_media_pool_change_history(project_root=self.project_root)

    def test_append_archives_once_and_logs_an_edit(self) -> None:
        self.tool("append_to_timeline", {"analysis_run_id": "run_a"})
        self.tool("append_to_timeline", {"analysis_run_id": "run_a"})
        self.assertEqual(self.calls, ["append_to_timeline", "append_to_timeline"])
        self.assertEqual(self._archives(), 1)
        self.assertEqual(len(brain_edits.get_brain_edit_history(project_root=self.project_root)), 2)

    def test_other_pool_writes_still_only_log_a_pool_change(self) -> None:
        """Control: creating a timeline changes no existing cut."""
        result = self.tool("create_timeline", {"analysis_run_id": "run_b", "name": "New"})
        self.assertEqual(result["_versioning"].get("category"), "media_pool")
        self.assertEqual(self._archives(), 0)
        self.assertEqual([r["action"] for r in self._pool_rows()], ["create_timeline"])


if __name__ == "__main__":
    unittest.main()
