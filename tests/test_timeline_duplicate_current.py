"""Issue #322: `timeline.duplicate` leaves the original timeline current.

Resolve makes the copy current. A caller who duplicated "as a backup, then
edit A" was editing the backup, and the response did not say which timeline
was current.
"""

from __future__ import annotations

import unittest
from unittest import mock

import src.server as server
from tests.fake_resolve import FakeResolve


class DuplicateKeepsCurrentTest(unittest.TestCase):
    def setUp(self):
        self.proj = FakeResolve(timeline=None).project
        self.a = self.proj.add_timeline("A", uid="uid-a")
        patcher = mock.patch.object(server, "_check", return_value=(object(), self.proj, None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_original_stays_current(self):
        result = server.timeline("duplicate", {"name": "A dup"})
        self.assertTrue(result["success"])
        self.assertEqual(result["name"], "A dup")
        self.assertEqual(self.proj.timelines[-1].name, "A dup")
        self.assertEqual(result["id"], self.proj.timelines[-1].uid)
        self.assertEqual(result["current"], "A")
        self.assertIs(self.proj.current, self.a)

    def test_make_current_keeps_the_copy(self):
        result = server.timeline("duplicate", {"name": "A dup", "make_current": True})
        self.assertEqual(result["current"], "A dup")
        self.assertEqual(self.proj.current.GetName(), "A dup")

    def test_a_pinned_duplicate_returns_to_the_callers_timeline(self):
        b = self.proj.add_timeline("B", uid="uid-b", current=True)
        result = server.timeline("duplicate", {"name": "A dup", "timeline_id": "uid-a"})
        self.assertEqual(result["id"], self.proj.timelines[-1].uid)
        self.assertIs(self.proj.current, b)
        # Found live on 19.1.3.7: `current` was read inside the pin and said "A".
        self.assertEqual(result["current"], "B")

    def test_a_pinned_make_current_duplicate_keeps_the_copy(self):
        b = self.proj.add_timeline("B", uid="uid-b", current=True)
        result = server.timeline("duplicate", {"name": "A dup", "timeline_id": "uid-a", "make_current": True})
        self.assertEqual(result["current"], "A dup")
        self.assertEqual(self.proj.current.GetName(), "A dup")


if __name__ == "__main__":
    unittest.main()
