"""A destructive handler that raises leaves a `failed` audit row.

The compound hook audited only calls that returned; one that raised left no
row at all, so the security log went silent exactly when something broke. The
granular hook already recorded these.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from src.utils import destructive_hook
from tests.test_archive_failure_honesty import _Fixture


class HandlerExceptionIsAudited(_Fixture):
    def _raising(self, tool: str):
        @destructive_hook.destructive_op(tool)
        def handler(action: str, params=None):
            raise ValueError("handler broke")
        return handler

    def test_timeline_path(self) -> None:
        with self.assertRaises(ValueError):
            self._raising("timeline")("add_track", {"track_type": "video"})
        self.assertIn(("failed", "ValueError"), self._audit_reasons())
        self.assertNotIn(("allowed", None), self._audit_reasons())

    def test_media_pool_path(self) -> None:
        action = "append_to_timeline"
        self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL["media_pool"])
        with self.assertRaises(ValueError):
            self._raising("media_pool")(action, {})
        failed = [e for e in self._rows() if e.get("status") == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].get("project_root"), self.project_root)

    def test_no_version_context_path(self) -> None:
        destructive_hook.register_project_root_provider(lambda: None)
        with self.assertRaises(ValueError):
            self._raising("timeline")("add_track", {"track_type": "video"})
        self.assertIn(("failed", "ValueError"), self._audit_reasons())

    def _rows(self) -> list:
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, encoding="utf-8") as fh:
            return [e for e in map(json.loads, fh) if e]

    def test_exactly_one_failed_row(self) -> None:
        with self.assertRaises(ValueError):
            self._raising("timeline")("add_track", {"track_type": "video"})
        statuses = [status for status, _ in self._audit_reasons()]
        self.assertEqual(statuses.count("failed"), 1)

    def test_non_timeline_write_path(self) -> None:
        tool = "lut"
        action = sorted(destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])[0]
        self.assertIn(tool, destructive_hook.NON_TIMELINE_WRITE_TOOLS)
        with self.assertRaises(ValueError):
            self._raising(tool)(action, {})
        self.assertIn(("failed", "ValueError"), self._audit_reasons())

    def test_pending_confirm_path_names_the_token_step(self) -> None:
        destructive_hook.register_pending_confirm_check(lambda *a: True)
        with self.assertRaises(ValueError):
            self._raising("timeline")("delete_track", {})
        self.assertIn(("failed", "ValueError; during_confirm_token_issue"),
                      self._audit_reasons())

    def test_failed_archive_is_kept_on_the_failure_row(self) -> None:
        self._duplicate_fails()
        with self.assertRaises(ValueError):
            self._raising("timeline")("add_track", {"track_type": "video"})
        self.assertIn(("failed", "ValueError; archive_failed"), self._audit_reasons())

    def test_keyboard_interrupt_is_audited_and_propagates(self) -> None:
        @destructive_hook.destructive_op("timeline")
        def handler(action: str, params=None):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            handler("add_track", {"track_type": "video"})
        self.assertIn(("failed", "KeyboardInterrupt"), self._audit_reasons())

    def test_audit_write_failure_does_not_mask_the_handler_error(self) -> None:
        real = destructive_hook._audit_security_event

        def flaky(**kw):
            if kw.get("status") == "failed":
                raise OSError("disk full")
            return real(**kw)

        with mock.patch.object(destructive_hook, "_audit_security_event", flaky):
            with self.assertRaises(ValueError):
                self._raising("timeline")("add_track", {"track_type": "video"})

    def test_granular_audit_write_failure_does_not_mask(self) -> None:
        @destructive_hook.granular_destructive_op("fake_granular", risk_level="low")
        def tool():
            raise ValueError("granular broke")

        with mock.patch.object(destructive_hook, "_audit_security_event",
                               side_effect=OSError("disk full")):
            with self.assertRaises(ValueError):
                tool()

    def test_returning_handler_still_audits_allowed_once(self) -> None:
        @destructive_hook.destructive_op("timeline")
        def handler(action: str, params=None):
            return {"success": True}
        handler("add_track", {"track_type": "video"})
        statuses = [status for status, _ in self._audit_reasons()]
        self.assertEqual(statuses.count("allowed"), 1)
        self.assertNotIn("failed", statuses)


if __name__ == "__main__":
    unittest.main()
