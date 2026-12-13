"""Confirmation-token coverage for raw timeline_item_color.copy_grades."""

import unittest
from unittest import mock

import src.server as compound
from tests.fake_resolve import FakeResolve


class RawCopyGradesConfirmationTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve(page="color")
        self.timeline = self.resolve.timeline
        self.source = self.timeline.add_item("source", 86400, 24, uid="source-1")
        self.target = self.timeline.add_item("target", 86424, 24, uid="target-1")
        self.timeline.add_item("target", 86448, 24, uid="target-2")
        compound._CONFIRM_TOKENS.clear()
        self.patches = [
            mock.patch.object(compound, "_check", return_value=(mock.Mock(), mock.Mock(), None)),
            mock.patch.object(compound, "_get_item", return_value=(self.timeline, self.source, None)),
            mock.patch.object(compound, "_get_tl", return_value=(mock.Mock(), self.timeline, None)),
            mock.patch.object(compound, "_confirm_token_required", return_value=True),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        compound._CONFIRM_TOKENS.clear()

    def _copies(self):
        return [[target.uid for target in args[0]] for name, args in self.resolve.log
                if name == "TimelineItem.CopyGrades"]

    def _params(self, **extra):
        return {
            "target_ids": ["target-1"],
            "acknowledge_trap": True,
            **extra,
        }

    def test_raw_copy_grades_without_token_returns_confirmation_required(self):
        out = compound.timeline_item_color("copy_grades", self._params())

        self.assertEqual(out["status"], "confirmation_required")
        self.assertEqual(out["error"]["code"], "CONFIRMATION_REQUIRED")
        self.assertEqual(out["preview"]["operation"], "timeline_item_color.copy_grades")
        self.assertEqual(out["preview"]["target_ids"], ["target-1"])
        self.assertEqual(self._copies(), [])

    def test_raw_copy_grades_with_token_mutates_once(self):
        first = compound.timeline_item_color("copy_grades", self._params())
        token = first["confirm_token"]

        second = compound.timeline_item_color(
            "copy_grades",
            self._params(confirm_token=token),
        )

        self.assertTrue(second["success"])
        self.assertEqual(self._copies(), [["target-1"]])

    def test_raw_copy_grades_rejects_token_when_params_change(self):
        first = compound.timeline_item_color("copy_grades", self._params())
        token = first["confirm_token"]

        changed = compound.timeline_item_color(
            "copy_grades",
            {
                "target_ids": ["target-1", "target-2"],
                "acknowledge_trap": True,
                "confirm_token": token,
            },
        )

        self.assertEqual(changed["error"]["code"], "CONFIRM_TOKEN_FINGERPRINT_MISMATCH")
        self.assertEqual(self._copies(), [])

    def test_raw_copy_grades_with_no_resolved_targets_refuses_before_token(self):
        out = compound.timeline_item_color(
            "copy_grades",
            self._params(target_ids=["missing-1"]),
        )

        self.assertEqual(out["error"]["code"], "NO_COPY_GRADE_TARGETS")
        self.assertEqual(out["error"]["category"], "invalid_input")
        self.assertEqual(out["error"]["state"]["missing"], ["missing-1"])
        self.assertNotIn("confirm_token", out)
        self.assertEqual(self._copies(), [])

    def test_trap_acknowledgement_is_still_required_before_confirmation(self):
        out = compound.timeline_item_color("copy_grades", {"target_ids": ["target-1"]})

        self.assertEqual(out["retry_with"], {"acknowledge_trap": True})
        self.assertNotIn("confirm_token", out)
        self.assertEqual(self._copies(), [])

    def test_one_missing_target_refuses_them_all(self):
        out = compound.timeline_item_color("copy_grades", self._params(target_ids=["target-1", "gone"]))
        self.assertEqual(out["error"]["state"]["missing"], ["gone"])
        self.assertNotIn("confirm_token", out)
        self.assertEqual(self._copies(), [])


if __name__ == "__main__":
    unittest.main()
