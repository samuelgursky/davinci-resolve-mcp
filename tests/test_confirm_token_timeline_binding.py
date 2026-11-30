"""Issue #408: confirm_token must bind to the target timeline at issue time.

Between dry-run / token issuance and confirmation execute, a concurrent agent
or user can call set_current and switch DaVinci Resolve to a different timeline.
Without timeline binding on the confirm token, the execute call silently lands
on the new current timeline instead of the one the operator confirmed.
"""

from __future__ import annotations

import unittest
from unittest import mock

import src.granular.common as gc
import src.granular.timeline_item as gti
import src.server as s
from src.utils import destructive_hook
from src.utils.confirm_tokens import ConfirmTokenStore
from tests.test_ripple_insert import (
    MediaPoolStub,
    ProjectStub,
    _insert_params,
    _ripple_fixture,
)


class _StubTimeline:
    def __init__(self, name: str, uid: str) -> None:
        self._name = name
        self._uid = uid
        self.deleted_tracks: list[tuple[str, int]] = []

    def GetName(self) -> str:
        return self._name

    def GetUniqueId(self) -> str:
        return self._uid

    def GetItemListInTrack(self, _track_type: str, _index: int):
        return []

    def DeleteTrack(self, track_type: str, index: int) -> bool:
        self.deleted_tracks.append((track_type, index))
        return True


class _SwitchableProject(ProjectStub):
    def __init__(self, media_pool, current) -> None:
        super().__init__(media_pool)
        self.current = current

    def GetCurrentTimeline(self):
        return self.current


class _FakeItem:
    def __init__(self, name: str, uid: str) -> None:
        self._name = name
        self._uid = uid
        self.copy_calls: list[list[object]] = []

    def GetName(self) -> str:
        return self._name

    def GetUniqueId(self) -> str:
        return self._uid

    def CopyGrades(self, targets) -> bool:
        self.copy_calls.append(list(targets))
        return True


class _GranularTimeline:
    def __init__(self, name: str, uid: str) -> None:
        self._name = name
        self._uid = uid
        self.items = [
            _FakeItem(f"{name}-src", f"{uid}-0"),
            _FakeItem(f"{name}-dst", f"{uid}-1"),
        ]

    def GetName(self) -> str:
        return self._name

    def GetUniqueId(self) -> str:
        return self._uid

    def GetItemListInTrack(self, _track_type: str, _index: int):
        return list(self.items)


class ConfirmTokenStoreTimelineBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ConfirmTokenStore(err=s._err, required=lambda: True)
        self.tl_x = {"id": "uid-x", "name": "Arm X"}
        self.tl_y = {"id": "uid-y", "name": "Arm Y"}

    def test_issue_exposes_target_timeline_and_consume_accepts_same_timeline(self) -> None:
        issued = self.store.issue(
            action="timeline.ripple_insert",
            params={"dry_run": False},
            preview={"operation": "timeline.ripple_insert"},
            target_timeline=self.tl_x,
        )
        self.assertEqual(issued["target_timeline"], self.tl_x)
        blocked = self.store.consume(
            action="timeline.ripple_insert",
            params={"dry_run": False, "confirm_token": issued["confirm_token"]},
            target_timeline=self.tl_x,
        )
        self.assertIsNone(blocked)

    def test_consume_refuses_when_current_timeline_changed_and_spends_token(self) -> None:
        issued = self.store.issue(
            action="timeline.ripple_insert",
            params={"dry_run": False},
            preview={"operation": "timeline.ripple_insert"},
            target_timeline=self.tl_x,
        )
        token = issued["confirm_token"]
        blocked = self.store.consume(
            action="timeline.ripple_insert",
            params={"dry_run": False, "confirm_token": token},
            target_timeline=self.tl_y,
        )
        self.assertIsNotNone(blocked)
        err = blocked["error"]
        self.assertEqual(err["code"], "TIMELINE_CHANGED")
        self.assertEqual(err["category"], "busy")
        self.assertFalse(err["retryable"])
        self.assertEqual(err["state"]["expected_timeline"], self.tl_x)
        self.assertEqual(err["state"]["current_timeline"], self.tl_y)
        self.assertIn("Arm X", err["message"])
        self.assertIn("Arm Y", err["message"])
        self.assertIn("uid-x", err["remediation"])

        # Token was spent by the failed validation (single-use).
        replay = self.store.consume(
            action="timeline.ripple_insert",
            params={"dry_run": False, "confirm_token": token},
            target_timeline=self.tl_x,
        )
        self.assertIsNotNone(replay)
        self.assertEqual(replay["error"]["code"], "CONFIRM_TOKEN_INVALID")


class RippleInsertConfirmTokenTimelineBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        s._CONFIRM_TOKENS.clear()

    def test_ripple_insert_refuses_when_timeline_switches_between_issue_and_execute(self) -> None:
        proj_x, tl_x, mp_x, _ = _ripple_fixture()
        proj_y, tl_y, mp_y, _ = _ripple_fixture()
        tl_y.GetUniqueId = lambda: "timeline-2"
        tl_y.GetName = lambda: "Arm Y"

        with mock.patch.object(s, "_confirm_token_required", return_value=True):
            issued = s._timeline_ripple_insert_impl(proj_x, tl_x, _insert_params(dry_run=False))
            self.assertEqual(issued["status"], "confirmation_required")
            token = issued["confirm_token"]
            self.assertEqual(issued["target_timeline"]["id"], "timeline-1")

            # Concurrent session switches current timeline to Arm Y before execute.
            exec_params = {**_insert_params(dry_run=False), "confirm_token": token}
            out = s._timeline_ripple_insert_impl(proj_y, tl_y, exec_params)

        self.assertNotIn("success", out)
        err = out["error"]
        self.assertEqual(err["code"], "TIMELINE_CHANGED")
        self.assertEqual(err["state"]["expected_timeline"]["id"], "timeline-1")
        self.assertEqual(err["state"]["current_timeline"]["id"], "timeline-2")
        self.assertEqual(mp_y.append_count, 0, "must not mutate the other timeline")
        self.assertEqual(len(tl_y.GetItemListInTrack("video", 1)), 3)
        self.assertEqual(mp_x.append_count, 0)
        self.assertEqual(len(tl_x.GetItemListInTrack("video", 1)), 3)

    def test_ripple_insert_succeeds_when_timeline_is_unchanged(self) -> None:
        proj_x, tl_x, mp_x, _ = _ripple_fixture()
        with mock.patch.object(s, "_confirm_token_required", return_value=True):
            issued = s._timeline_ripple_insert_impl(proj_x, tl_x, _insert_params(dry_run=False))
            token = issued["confirm_token"]
            out = s._timeline_ripple_insert_impl(
                proj_x, tl_x, {**_insert_params(dry_run=False), "confirm_token": token}
            )
        self.assertTrue(out["success"])
        self.assertGreater(mp_x.append_count, 0)


class ServerConfirmTokenScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        s._CONFIRM_TOKENS.clear()

    def test_delete_track_refuses_when_current_timeline_moved(self) -> None:
        tl_x = _StubTimeline("Arm X", "uid-x")
        tl_y = _StubTimeline("Arm Y", "uid-y")
        proj = _SwitchableProject(media_pool=None, current=tl_x)
        with (
            mock.patch.object(s, "get_resolve", return_value=None),
            mock.patch.object(s, "_check", return_value=(object(), proj, None)),
            mock.patch.object(s, "_confirm_token_required", return_value=True),
            mock.patch.object(destructive_hook, "is_strict_required", return_value=False),
        ):
            issued = s.timeline(
                "delete_track",
                {"track_type": "video", "index": 1},
            )
            self.assertEqual(issued["status"], "confirmation_required")
            self.assertEqual(issued["target_timeline"], {"name": "Arm X", "id": "uid-x"})
            token = issued["confirm_token"]

            proj.current = tl_y
            out = s.timeline(
                "delete_track",
                {
                    "track_type": "video",
                    "index": 1,
                    "confirm_token": token,
                },
            )

        self.assertEqual(out["error"]["code"], "TIMELINE_CHANGED")
        self.assertEqual(out["error"]["state"]["expected_timeline"]["id"], "uid-x")
        self.assertEqual(out["error"]["state"]["current_timeline"]["id"], "uid-y")
        self.assertEqual(tl_x.deleted_tracks, [])
        self.assertEqual(tl_y.deleted_tracks, [])

    def test_non_timeline_action_is_not_blocked_by_timeline_switch(self) -> None:
        tl_x = _StubTimeline("Arm X", "uid-x")
        tl_y = _StubTimeline("Arm Y", "uid-y")
        with mock.patch.object(s, "_confirm_token_required", return_value=True):
            with mock.patch.object(s, "_current_timeline_of", return_value=tl_x):
                issued = s._issue_confirm_token(
                    action="media_pool.delete_clips",
                    params={"clip_ids": ["c-1"]},
                    preview={"operation": "media_pool.delete_clips"},
                )
            with mock.patch.object(s, "_current_timeline_of", return_value=tl_y):
                blocked = s._consume_confirm_token(
                    action="media_pool.delete_clips",
                    params={"clip_ids": ["c-1"], "confirm_token": issued["confirm_token"]},
                )
        self.assertIsNone(blocked)


class GranularCopyGradesTimelineBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        gc.CONFIRM_TOKENS.tokens.clear()

    def test_granular_ti_copy_grades_refuses_when_timeline_changed(self) -> None:
        tl_x = _GranularTimeline("Arm X", "uid-x")
        tl_y = _GranularTimeline("Arm Y", "uid-y")
        state = {"tl": tl_x}

        with (
            mock.patch.object(gti, "_get_timeline", side_effect=lambda: (object(), state["tl"], None)),
            mock.patch.object(gc, "_confirm_token_required", return_value=True),
        ):
            issued = gti.ti_copy_grades(
                target_item_indices=[1],
                source_item_index=0,
                acknowledge_trap=True,
            )
            self.assertEqual(issued["status"], "confirmation_required")
            token = issued["confirm_token"]

            state["tl"] = tl_y
            out = gti.ti_copy_grades(
                target_item_indices=[1],
                source_item_index=0,
                acknowledge_trap=True,
                confirm_token=token,
            )

        self.assertFalse(out["success"])
        self.assertEqual(out["code"], "TIMELINE_CHANGED")
        self.assertEqual(tl_x.items[0].copy_calls, [])
        self.assertEqual(tl_y.items[0].copy_calls, [])


if __name__ == "__main__":
    unittest.main()
