"""Safe mode refuses an action it cannot rate.

Safe mode used to block only an established HIGH or CRITICAL and let anything
unrated through, on the grounds that most registered writes had no rating (80
of 108 at the time). Every action the compound tools dispatch is rated now, so
an unrated one is a new action that skipped classification; safe mode refuses
it. Rated reads and navigation still pass, and an unknown action name still
reaches the tool's own "unknown action" error.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from src.utils import destructive_hook, timeline_brain_db


class SafeModeFailsClosedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
                      destructive_hook._PENDING_CONFIRM_CHECK)
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = os.path.join(self.tmp.name, "audit.jsonl")
        self._prefs(safe_mode=True)
        destructive_hook.register_project_root_provider(lambda: None)
        self.calls: list = []

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
         destructive_hook._PENDING_CONFIRM_CHECK) = self.saved
        timeline_brain_db.close_all()  # Windows cannot delete an open SQLite file
        self.tmp.cleanup()

    def _prefs(self, *, safe_mode: bool) -> None:
        values = {"destructive.safe_mode": safe_mode, "destructive.audit_log": True,
                  "destructive.audit_log_path": self.audit}
        destructive_hook.register_preference_provider(values.get)

    def _tool(self, name: str):
        @destructive_hook.destructive_op(name)
        def fake(action: str, params=None):
            self.calls.append(action)
            return {"success": True}
        return fake

    def test_an_unrated_action_is_refused_with_an_audit_row(self) -> None:
        result = self._tool("synthetic_tool")("frobnicate_everything", {})
        self.assertEqual(self.calls, [])
        self.assertEqual(result["status"], "blocked_by_security_policy")
        self.assertFalse(result["security"]["risk_established"])
        self.assertIn("no established risk rating", result["error"]["message"])
        with open(self.audit, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(any(r.get("reason") == "safe_mode_unrated" for r in rows), rows)

    def test_the_override_lets_one_call_through(self) -> None:
        self._tool("synthetic_tool")("frobnicate_everything", {"allow_risky_operation": True})
        self.assertEqual(self.calls, ["frobnicate_everything"])

    def test_safe_mode_off_lets_it_through(self) -> None:
        self._prefs(safe_mode=False)
        self._tool("synthetic_tool")("frobnicate_everything", {})
        self.assertEqual(self.calls, ["frobnicate_everything"])

    def test_rated_reads_and_low_writes_still_pass(self) -> None:
        """Control: what is rated LOW (a read, navigation, a marker) is allowed."""
        tool = self._tool("timeline")
        tool("clip_where", {})
        tool("set_current", {})
        self._tool("timeline_markers")("add", {})
        self.assertEqual(self.calls, ["clip_where", "set_current", "add"])

    def test_an_unknown_action_on_a_real_tool_reaches_its_own_error(self) -> None:
        self._tool("timeline")("no_such_action", {})
        self.assertEqual(self.calls, ["no_such_action"])

    def test_the_stale_rationale_is_gone(self) -> None:
        self.assertNotIn("80 of the 108", destructive_hook._safe_mode_allows.__doc__ or "")


if __name__ == "__main__":
    unittest.main()
