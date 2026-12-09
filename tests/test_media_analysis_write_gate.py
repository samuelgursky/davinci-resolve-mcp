"""media_analysis's writes go through the write gate.

The tool had no `@_destructive_op`, so safe mode, the audit log and the dry-run
refusal never saw it: `cleanup_artifacts` with `frames_only=false` (which
deletes the analysis root, brain DB and its human corrections included) ran
under safe mode like a read. The write ratchet read only sync tools, so it
never noticed. Its 63 unrated actions are rated now and its writes registered.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from src import server
from src.utils import destructive_hook, timeline_brain_db
from src.utils.execution_lifecycle import classify_operation_risk


class MediaAnalysisWriteGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
                      destructive_hook._PENDING_CONFIRM_CHECK)
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = os.path.join(self.tmp.name, "audit.jsonl")
        values = {"destructive.safe_mode": True, "destructive.audit_log": True,
                  "destructive.audit_log_path": self.audit}
        destructive_hook.register_preference_provider(values.get)
        destructive_hook.register_project_root_provider(lambda: None)
        self.reached = []

        def fake_check():
            self.reached.append(True)
            return None, None, {"success": False, "error": "stopped after the gate"}

        patcher = mock.patch.object(server, "_check", fake_check)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
         destructive_hook._PENDING_CONFIRM_CHECK) = self.saved
        timeline_brain_db.close_all()
        self.tmp.cleanup()

    def _call(self, action, params):
        return asyncio.run(server.media_analysis(action, params))

    def test_deleting_the_whole_analysis_root_is_blocked_by_safe_mode(self):
        result = self._call("cleanup_artifacts", {"frames_only": False})
        self.assertEqual(self.reached, [], "the body ran under safe mode")
        self.assertEqual(result.get("status"), "blocked_by_security_policy")
        with open(self.audit, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(any(r.get("action") == "cleanup_artifacts" for r in rows), rows)

    def test_frames_only_cleanup_is_medium_and_runs(self):
        self._call("cleanup_artifacts", {})
        self.assertEqual(self.reached, [True])

    def test_a_publish_dry_run_reaches_the_native_preview(self):
        """Not refused as 'dry run unavailable': the publish helper previews itself."""
        result = self._call("publish_clip_metadata", {"dry_run": True})
        self.assertEqual(self.reached, [True])
        self.assertNotIn("dry_run_unavailable", json.dumps(result))

    def test_low_writes_and_reads_still_run_under_safe_mode(self):
        self._call("set_panel_state", {})
        self._call("summarize", {})
        self.assertEqual(self.reached, [True, True])

    def test_ratings(self):
        def level(action, params=None):
            return classify_operation_risk("media_analysis", action, params or {}).level.value
        self.assertEqual(level("cleanup_artifacts", {"frames_only": False}), "high")
        self.assertEqual(level("cleanup_artifacts"), "medium")
        self.assertEqual(level("publish_clip_metadata"), "medium")
        self.assertEqual(level("commit_entities"), "low")
        self.assertFalse(classify_operation_risk("media_analysis", "summarize", {}).destructive)

    def test_its_writes_never_archive_a_timeline(self):
        self.assertIn("media_analysis", destructive_hook.NON_TIMELINE_WRITE_TOOLS)
        self.assertIn("publish_clip_metadata", destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL["media_analysis"])


if __name__ == "__main__":
    unittest.main()
