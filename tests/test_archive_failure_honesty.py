"""A failed pre-mutation archive must be reported as failed, and act like it.

`ensure_versioned_before_mutation` used to return `archived: True` whatever
`archive_current_timeline` returned, so a failed DuplicateTimeline let strict
actions (delete_track, ripple deletes) run unarchived and every caller was told
a version existed. These tests drive the real hook with a project whose archive
fails in each of the two ways it can.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from src.utils import destructive_hook, timeline_brain_db, timeline_versioning
from tests.test_timeline_versioning import _MockProject, _MockTimeline


class _Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="archive_honesty_")
        self.project_root = os.path.join(self.tmp, "project")
        os.makedirs(self.project_root, exist_ok=True)
        self.timeline = _MockTimeline("Edit")
        self.project = _MockProject(self.timeline)
        self.saved_provider = destructive_hook._PROVIDER
        self.saved_pending = destructive_hook._PENDING_CONFIRM_CHECK
        self.saved_prefs = destructive_hook._PREFERENCE_PROVIDER
        self.audit_path = os.path.join(self.tmp, "security-audit.jsonl")
        destructive_hook.register_preference_provider(lambda key: {
            "destructive.audit_log": True,
            "destructive.audit_log_path": self.audit_path,
        }.get(key))
        destructive_hook.register_project_root_provider(
            lambda: (None, self.project, self.project_root, "Proj")
        )
        destructive_hook.register_pending_confirm_check(lambda *a: False)

    def tearDown(self) -> None:
        destructive_hook._PROVIDER = self.saved_provider
        destructive_hook._PENDING_CONFIRM_CHECK = self.saved_pending
        destructive_hook._PREFERENCE_PROVIDER = self.saved_prefs
        timeline_brain_db.reset_for_test(self.project_root)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _duplicate_fails(self) -> None:
        self.timeline.DuplicateTimeline = lambda name: None  # type: ignore[method-assign]

    def _switch_back_fails(self) -> None:
        # Duplication works (and, like Resolve, makes the copy current), but
        # switching back to the working timeline is refused.
        def dup(name: str) -> _MockTimeline:
            copy = _MockTimeline(name, unique_id="tl_copy")
            self.project._timelines.append(copy)
            self.project._current_timeline = copy
            return copy
        self.timeline.DuplicateTimeline = dup  # type: ignore[method-assign]
        self.project.SetCurrentTimeline = lambda tl: False  # type: ignore[method-assign]

    def _duplicate_raises_after_switching(self) -> None:
        # Resolve made the copy current, then the call raised.
        def dup(name: str) -> _MockTimeline:
            self.project._current_timeline = _MockTimeline(name, unique_id="tl_copy")
            raise RuntimeError("bridge dropped")
        self.timeline.DuplicateTimeline = dup  # type: ignore[method-assign]

    def _audit_reasons(self) -> list:
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, encoding="utf-8") as fh:
            return [(e.get("status"), e.get("reason")) for e in map(json.loads, fh) if e]

    def _wrapped(self, calls: list):
        @destructive_hook.destructive_op("timeline")
        def fake_timeline(action: str, params=None):
            calls.append(action)
            return {"success": True}
        return fake_timeline


class EnsureVersionedReportsTheArchiveOutcome(_Fixture):
    def test_failed_duplicate_is_not_archived(self) -> None:
        self._duplicate_fails()
        result = timeline_versioning.ensure_versioned_before_mutation(
            resolve=None, project=self.project, project_root=self.project_root,
            analysis_run_id="run_fail",
        )
        self.assertIs(result["archived"], False)
        self.assertEqual(result["skipped_reason"], "archive_failed")
        self.assertIn("DuplicateTimeline", result["error"])

    def test_successful_archive_still_reports_archived(self) -> None:
        result = timeline_versioning.ensure_versioned_before_mutation(
            resolve=None, project=self.project, project_root=self.project_root,
            analysis_run_id="run_ok",
        )
        self.assertIs(result["archived"], True)
        self.assertEqual(result["version"], 1)
        self.assertNotIn("skipped_reason", result)


class StrictActionsRefuseAFailedArchive(_Fixture):
    def test_strict_delete_track_does_not_run_when_duplicate_fails(self) -> None:
        self._duplicate_fails()
        calls: list = []
        result = self._wrapped(calls)("delete_track", {"confirm_token": "x"})
        self.assertEqual(calls, [], msg="delete_track ran with no archive")
        self.assertFalse(result["success"])
        self.assertTrue(result["_versioning"]["strict_block"])

    def test_strict_delete_track_runs_when_archive_lands(self) -> None:
        calls: list = []
        result = self._wrapped(calls)("delete_track", {"confirm_token": "x"})
        self.assertEqual(calls, ["delete_track"])
        self.assertTrue(result["_versioning"]["archived"])


class NonStrictActionsOnAFailedArchive(_Fixture):
    def test_runs_and_says_the_archive_failed(self) -> None:
        self._duplicate_fails()
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, ["add_track"])
        self.assertIs(result["_versioning"]["archived"], False)
        self.assertIn("DuplicateTimeline", result["_versioning"]["archive_error"])

    def test_refuses_when_resolve_is_left_on_the_archive_copy(self) -> None:
        self._switch_back_fails()
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, [], msg="the edit would have landed on the archive copy")
        self.assertFalse(result["success"])
        self.assertEqual(
            result["_versioning"]["archived_timeline_name"], "Edit_archived_v01")

    def test_successful_archive_has_no_archive_error(self) -> None:
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, ["add_track"])
        self.assertTrue(result["_versioning"]["archived"])
        self.assertNotIn("archive_error", result["_versioning"])


class ReviewFollowUps(_Fixture):
    """Paths the first version of this fix left open."""

    def test_archive_that_raises_is_reported_and_audited(self) -> None:
        self.timeline.DuplicateTimeline = lambda name: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("bridge dropped"))
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, ["add_track"])
        self.assertIn("bridge dropped", result["_versioning"]["archive_error"])
        self.assertIn(("allowed", "archive_failed"), self._audit_reasons())

    def test_archive_that_raises_after_switching_to_the_copy_refuses(self) -> None:
        self._duplicate_raises_after_switching()
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, [])
        self.assertTrue(result["_versioning"]["left_on_archive_copy"])

    def test_strict_with_failed_switch_back_names_the_copy(self) -> None:
        self._switch_back_fails()
        calls: list = []
        result = self._wrapped(calls)("delete_track", {"confirm_token": "x"})
        self.assertEqual(calls, [])
        self.assertTrue(result["_versioning"]["strict_block"])
        self.assertEqual(result["_versioning"]["archived_timeline_name"], "Edit_archived_v01")
        message = result["error"] if isinstance(result["error"], str) else result["error"].get("message", "")
        self.assertIn("Edit_archived_v01", message)
        self.assertIn(("blocked", "archive_left_on_copy"), self._audit_reasons())

    def test_retry_while_on_the_archive_copy_refuses_and_does_not_archive_it(self) -> None:
        self.project._current_timeline = _MockTimeline("Edit_archived_v01", unique_id="tl_copy")
        calls: list = []
        result = self._wrapped(calls)("add_track", {"track_type": "video"})
        self.assertEqual(calls, [])
        self.assertTrue(result["_versioning"]["left_on_archive_copy"])
        conn = timeline_brain_db.connect(self.project_root)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM timeline_versions").fetchone()[0], 0)

    def test_left_on_copy_audit_row_on_non_strict(self) -> None:
        self._switch_back_fails()
        self._wrapped([])("add_track", {"track_type": "video"})
        self.assertIn(("blocked", "archive_left_on_copy"), self._audit_reasons())


if __name__ == "__main__":
    unittest.main()
