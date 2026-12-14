"""timeline.delete_clips must read ripple the way a caller meant it.

Several MCP clients send booleans as strings. A bare bool() test turns
ripple="false" into a ripple delete: Resolve closes the gap and shifts every
downstream item, for a caller who explicitly declined that. The handler, the
lift_range path, the confirm-token gate, the strict-archive rule and the risk
classifier all have to agree on the same coerced value.
"""
import unittest
from unittest import mock

import src.server as s
from src.utils import destructive_hook
from src.utils.execution_lifecycle import classify_operation_risk
from tests.fake_resolve import FakeResolve


def _cut():
    resolve = FakeResolve()
    resolve.timeline.add_item("clip-a", 86400, 24, uid="a")
    return resolve


def _ripples(resolve):
    return [args[1] for name, args in resolve.log if name == "Timeline.DeleteClips"]


class RippleStringTest(unittest.TestCase):
    def _delete(self, params):
        resolve = _cut()
        with mock.patch.object(s, "get_resolve", return_value=resolve), \
             mock.patch.object(s, "_check", return_value=(resolve.manager, resolve.project, None)), \
             mock.patch.object(s, "_confirm_token_required", return_value=False),              mock.patch.object(destructive_hook, "is_strict_required", return_value=False):
            # No project is open offline, so the strict-archive refusal is
            # taken out of the way; its own ripple reading is tested below.
            return s.timeline("delete_clips", params), resolve

    def test_string_false_is_not_a_ripple_delete(self):
        res, resolve = self._delete({"clip_ids": ["a"], "ripple": "false"})
        self.assertTrue(res["success"])
        self.assertEqual(_ripples(resolve), [False])

    def test_string_true_is_still_a_ripple_delete(self):
        res, resolve = self._delete({"clip_ids": ["a"], "ripple": "true"})
        self.assertTrue(res["success"])
        self.assertEqual(_ripples(resolve), [True])

    def test_lift_range_string_false_is_not_a_ripple_delete(self):
        resolve = _cut()
        res = s._timeline_lift_range_impl(
            resolve.timeline, {"start_frame": 86400, "end_frame": 86424, "ripple": "false"})
        self.assertTrue(res["success"])
        self.assertEqual(_ripples(resolve), [False])

    def test_string_false_is_not_gated_as_ripple(self):
        params = {"clip_ids": ["a"], "ripple": "false"}
        with mock.patch.object(s, "_confirm_token_required", return_value=True):
            self.assertFalse(s._action_will_gate_pending_confirm("timeline", "delete_clips", params))
        self.assertFalse(destructive_hook.is_strict_required("timeline", "delete_clips", params))
        reasons = classify_operation_risk("timeline", "delete_clips", params).reasons
        self.assertNotIn("Ripple mode alters downstream timeline synchronization", reasons)


if __name__ == "__main__":
    unittest.main()
