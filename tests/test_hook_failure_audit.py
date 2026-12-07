"""A destructive handler that raises leaves a `failed` audit row.

The compound hook audited only calls that returned; one that raised left no
row at all, so the security log went silent exactly when something broke. The
granular hook already recorded these.
"""

from __future__ import annotations

import unittest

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
        action = sorted(destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL["media_pool"])[0]
        with self.assertRaises(ValueError):
            self._raising("media_pool")(action, {})
        self.assertIn(("failed", "ValueError"), self._audit_reasons())

    def test_no_version_context_path(self) -> None:
        destructive_hook.register_project_root_provider(lambda: None)
        with self.assertRaises(ValueError):
            self._raising("timeline")("add_track", {"track_type": "video"})
        self.assertIn(("failed", "ValueError"), self._audit_reasons())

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
