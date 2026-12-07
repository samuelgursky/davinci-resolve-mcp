"""Variant builders leave the current timeline's version chain alone.

`execute_selects`, `execute_tighten` and `execute_silence_ripple` build a NEW
timeline and never edit the one that was current. The hook still archived the
current timeline before each, adding a version that recorded no change.
`execute_swap` edits the timeline in place and keeps archiving.
"""

from __future__ import annotations

import unittest

from src.utils import destructive_hook, timeline_versioning
from tests.test_archive_failure_honesty import _Fixture

VARIANT_BUILDERS = ("execute_selects", "execute_tighten", "execute_silence_ripple")


class VariantBuildersDoNotArchive(_Fixture):
    def _run(self, action: str) -> dict:
        calls: list = []

        @destructive_hook.destructive_op("edit_engine")
        def handler(action: str, params=None):
            calls.append(action)
            return {"success": True}

        result = handler(action, {"plan_id": "p1", "confirm_token": "x"})
        self.assertEqual(calls, [action])
        return result

    def _versions(self) -> list:
        return timeline_versioning.list_timeline_versions(
            project_root=self.project_root, timeline_name="Edit")

    def test_variant_builders_add_no_version(self) -> None:
        for action in VARIANT_BUILDERS:
            with self.subTest(action=action):
                result = self._run(action)
                self.assertEqual(self._versions(), [])
                self.assertFalse(result["_versioning"]["archived"])
                self.assertEqual(result["_versioning"]["skipped_reason"],
                                 "source_timeline_unchanged")

    def test_variant_builders_are_still_audited(self) -> None:
        for action in VARIANT_BUILDERS:
            self._run(action)
        reasons = [r for s, r in self._audit_reasons() if s == "allowed"]
        self.assertEqual(reasons.count("source_timeline_unchanged"), len(VARIANT_BUILDERS))

    def test_variant_builders_stay_registered_destructive(self) -> None:
        for action in VARIANT_BUILDERS:
            self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL["edit_engine"])

    def test_execute_swap_still_archives(self) -> None:
        result = self._run("execute_swap")
        self.assertTrue(result["_versioning"]["archived"])
        self.assertEqual(len(self._versions()), 1)


if __name__ == "__main__":
    unittest.main()
