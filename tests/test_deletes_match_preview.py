"""A delete removes exactly what its preview listed, and nothing the caller did not name.

Resolve's scripting API has no razor: a range edit can only delete whole timeline
items. So a short cut inside a long clip either removes the whole clip or nothing.
These tests hold the range deletes to three rules:

- An item the range only partly covers is refused by default, and the refusal
  names it (name, track, item range, cut range). Removing it whole needs
  allow_partial_item_delete=true, and the preview then says the whole item goes.
- A confirm token is bound to the exact list of items the preview showed. If that
  list differs when the token is spent, the call is refused and nothing changes.
- overwrite_range clears only the destination tracks it writes to, unless
  all_tracks=true.

Also: rewriting a camera RAW sidecar (UpdateSidecar) needs a confirm token whose
preview names the item and the media file.

The fake timeline models several tracks, items that span a cut, and an item
the API cannot split or rebuild (a title with no Media Pool item).
"""
import unittest
from unittest import mock

import src.server as s

FPS = 24
TEN_MINUTES = 10 * 60 * FPS


class FakeMediaPoolItem:
    def __init__(self, uid, path):
        self.uid = uid
        self.path = path

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return self.path.rsplit("/", 1)[-1]

    def GetClipProperty(self, key=None):
        props = {"File Path": self.path}
        return props if key is None else props.get(key)


class FakeItem:
    def __init__(self, uid, name, start, end, *, media=None):
        self.uid = uid
        self.name = name
        self.start = start
        self.end = end
        self.media = media
        self.sidecar_updates = 0

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return self.name

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end

    def GetDuration(self):
        return self.end - self.start

    def GetSourceStartFrame(self):
        return 0

    def GetMediaPoolItem(self):
        return self.media

    def UpdateSidecar(self):
        self.sidecar_updates += 1
        return True


class FakeTimeline:
    def __init__(self, tracks, *, delete_ok=True):
        # {(track_type, index): [FakeItem, ...]}
        self.tracks = {key: list(items) for key, items in tracks.items()}
        self.deleted = []
        self.delete_ok = delete_ok

    def GetName(self):
        return "Cut"

    def GetUniqueId(self):
        return "tl-cut"

    def GetStartFrame(self):
        return 0

    def GetTrackCount(self, track_type):
        return max([i for (t, i) in self.tracks if t == track_type] or [0])

    def GetItemListInTrack(self, track_type, index):
        return list(self.tracks.get((track_type, index), []))

    def DeleteClips(self, items, ripple=False):
        if not self.delete_ok:
            return False
        gone = {id(it) for it in items}
        for key, track in self.tracks.items():
            self.tracks[key] = [it for it in track if id(it) not in gone]
        self.deleted.extend(it.GetUniqueId() for it in items)
        return True


def _interview_timeline():
    """V1: one ten-minute interview clip. V2: a title over part of it. A1: its audio."""
    media = FakeMediaPoolItem("mpi-1", "/media/A001.braw")
    return FakeTimeline({
        ("video", 1): [FakeItem("v-int", "Interview_A", 0, TEN_MINUTES, media=media)],
        ("video", 2): [FakeItem("v-title", "Lower Third", 6990, 7100)],
        ("audio", 1): [FakeItem("a-int", "Interview_A", 0, TEN_MINUTES, media=media)],
    })


def _run(tool, action, params, tl, *, gate=False):
    proj = mock.MagicMock()
    proj.GetCurrentTimeline.return_value = tl
    with mock.patch.object(s, "get_resolve", return_value=None), \
         mock.patch.object(s, "_check", return_value=(mock.Mock(), proj, None)), \
         mock.patch.object(s, "_confirm_token_required", return_value=gate):
        return getattr(s, tool)(action, params)


class ApplyCutsRefusesPartialItemsByDefault(unittest.TestCase):
    TWELVE_FRAME_CUT = [{"action": "lift", "span": {"start": 7000, "end": 7012}, "kind": "filler"}]

    def test_twelve_frame_cut_inside_ten_minute_clip_is_refused_and_named(self):
        tl = _interview_timeline()
        out = _run("timeline", "apply_cuts", {"cuts": self.TWELVE_FRAME_CUT, "dry_run": False}, tl)
        self.assertEqual(tl.deleted, [], "a 12-frame cut must not delete a ten-minute clip")
        self.assertEqual(out["applied"], 0)
        self.assertFalse(out["success"])
        refused = out["refused"]
        self.assertTrue(any(r["name"] == "Interview_A" and r["track"] == "V1" for r in refused), refused)
        row = next(r for r in refused if r["name"] == "Interview_A")
        self.assertEqual((row["item_start"], row["item_end"]), (0, TEN_MINUTES))
        self.assertEqual((row["range_start"], row["range_end"]), (7000, 7012))

    def test_dry_run_names_the_clip_it_would_refuse(self):
        tl = _interview_timeline()
        out = _run("timeline", "apply_cuts", {"cuts": self.TWELVE_FRAME_CUT}, tl)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["would_remove"], [])
        self.assertIn("Interview_A", [r["name"] for r in out["refused"]])
        self.assertEqual(tl.deleted, [])

    def test_opt_in_preview_says_the_whole_clip_goes(self):
        tl = _interview_timeline()
        out = _run("timeline", "apply_cuts", {
            "cuts": self.TWELVE_FRAME_CUT, "dry_run": False, "allow_partial_item_delete": True,
        }, tl, gate=True)
        self.assertEqual(out.get("status"), "confirmation_required")
        rows = out["preview"]["would_remove"]
        row = next(r for r in rows if r["name"] == "Interview_A")
        self.assertTrue(row["whole_item_beyond_range"])
        self.assertEqual((row["item_start"], row["item_end"]), (0, TEN_MINUTES))
        self.assertIn("whole", out["preview"]["warning"].lower())
        self.assertEqual(tl.deleted, [])

    def test_control_a_cut_covering_a_whole_clip_still_works(self):
        tl = FakeTimeline({
            ("video", 1): [FakeItem("v-a", "Shot_A", 0, 48), FakeItem("v-b", "Shot_B", 48, 96)],
        })
        out = _run("timeline", "apply_cuts", {
            "cuts": [{"action": "lift", "span": {"start": 48, "end": 96}}], "dry_run": False,
        }, tl)
        self.assertEqual(tl.deleted, ["v-b"])
        self.assertTrue(out["success"])
        self.assertEqual(out["applied"], 1)

    def test_preview_lists_every_item_on_every_track_by_name_track_and_range(self):
        tl = FakeTimeline({
            ("video", 1): [FakeItem("v-a", "Shot_A", 0, 48)],
            ("video", 2): [FakeItem("v-t", "Title", 0, 48)],
        })
        out = _run("timeline", "apply_cuts", {
            "cuts": [{"action": "lift", "span": {"start": 0, "end": 48}}], "dry_run": False,
        }, tl, gate=True)
        rows = out["preview"]["would_remove"]
        self.assertEqual(
            sorted((r["name"], r["track"], r["item_start"], r["item_end"]) for r in rows),
            [("Shot_A", "V1", 0, 48), ("Title", "V2", 0, 48)],
        )


class ApplyCutsTokenIsBoundToTheList(unittest.TestCase):
    CUT = [{"action": "lift", "span": {"start": 0, "end": 48}}]

    def _preview(self, tl):
        out = _run("timeline", "apply_cuts", {"cuts": self.CUT, "dry_run": False}, tl, gate=True)
        self.assertEqual(out.get("status"), "confirmation_required")
        return out["confirm_token"]

    def setUp(self):
        s._CONFIRM_TOKENS.clear()

    def test_list_changed_after_preview_is_refused_and_nothing_changes(self):
        tl = FakeTimeline({("video", 1): [FakeItem("v-a", "Shot_A", 0, 48)]})
        token = self._preview(tl)
        # Another item lands inside the range between preview and confirm.
        tl.tracks[("video", 2)] = [FakeItem("v-new", "Added_Later", 0, 48)]
        out = _run("timeline", "apply_cuts", {
            "cuts": self.CUT, "dry_run": False, "confirm_token": token,
        }, tl, gate=True)
        self.assertEqual(tl.deleted, [])
        self.assertEqual(out.get("error", {}).get("code"), "CONFIRM_TOKEN_STATE_CHANGED", out)

    def test_control_unchanged_list_is_applied(self):
        tl = FakeTimeline({("video", 1): [FakeItem("v-a", "Shot_A", 0, 48)]})
        token = self._preview(tl)
        out = _run("timeline", "apply_cuts", {
            "cuts": self.CUT, "dry_run": False, "confirm_token": token,
        }, tl, gate=True)
        self.assertEqual(tl.deleted, ["v-a"])
        self.assertTrue(out["success"], out)


class LiftRangeNamesTheTrack(unittest.TestCase):
    def test_refusal_rows_carry_track_and_both_ranges(self):
        tl = _interview_timeline()
        out = s._timeline_lift_range_impl(tl, {"start_frame": 7000, "end_frame": 7012})
        self.assertEqual(tl.deleted, [])
        row = out["blocked"][0]
        self.assertEqual(row["track"], "V1")
        self.assertEqual((row["range_start"], row["range_end"]), (7000, 7012))

    def test_expected_list_mismatch_deletes_nothing(self):
        tl = FakeTimeline({("video", 1): [FakeItem("v-a", "A", 0, 48)]})
        out = s._timeline_lift_range_impl(
            tl, {"start_frame": 0, "end_frame": 48}, expected_ids=["something-else"])
        self.assertEqual(tl.deleted, [])
        self.assertFalse(out.get("success"))


class OverwriteRangeTouchesOnlyTheDestinationTracks(unittest.TestCase):
    def _world(self):
        media = FakeMediaPoolItem("mpi-2", "/media/B002.mov")
        return FakeTimeline({
            ("video", 1): [
                FakeItem("src", "Source", 0, 48, media=media),
                FakeItem("dest", "Dest_V1", 1000, 1048, media=media),
            ],
            ("video", 2): [FakeItem("v2", "Graphic_V2", 1000, 1048)],
        })

    def _overwrite(self, tl, **extra):
        appended = []

        def fake_append(mp, tl_, item, **kw):
            appended.append((item.GetUniqueId(), kw.get("dest_track"), kw.get("record_frame")))
            return {"success": True}, None, None

        params = {"start_frame": 0, "end_frame": 48, "record_frame": 1000, "track_indices": [1]}
        params.update(extra)
        with mock.patch.object(s, "_append_and_recover_timeline_item", side_effect=fake_append):
            out = _run("timeline", "overwrite_range", params, tl)
        return out, appended

    def test_other_tracks_of_the_same_type_are_left_alone(self):
        tl = self._world()
        out, appended = self._overwrite(tl)
        self.assertEqual(tl.deleted, ["dest"])
        self.assertEqual(appended, [("src", 1, 1000)])
        self.assertEqual([r["name"] for r in out["deleted_destination_items"]], ["Dest_V1"])

    def test_all_tracks_opt_in_clears_every_track_of_the_type(self):
        tl = self._world()
        self._overwrite(tl, all_tracks=True)
        self.assertEqual(sorted(tl.deleted), ["dest", "v2"])

    def test_partial_destination_overlap_is_refused_and_named(self):
        tl = self._world()
        tl.tracks[("video", 1)][1] = FakeItem("long", "Long_Take", 900, 900 + TEN_MINUTES)
        out, appended = self._overwrite(tl)
        self.assertEqual(tl.deleted, [])
        self.assertEqual(appended, [])
        self.assertIn("Long_Take", [r["name"] for r in out["blocked"]])

    def test_source_inside_destination_is_refused(self):
        tl = self._world()
        out, appended = self._overwrite(tl, record_frame=24)
        self.assertEqual(tl.deleted, [])
        self.assertEqual(appended, [])
        self.assertIn("error", out)

    def test_failed_delete_appends_nothing(self):
        tl = self._world()
        tl.delete_ok = False
        out, appended = self._overwrite(tl)
        self.assertEqual(appended, [])
        self.assertIn("error", out)


class ExecuteSwapDoesNotDeleteAWholeNeighbour(unittest.TestCase):
    def test_stale_slot_inside_a_long_item_deletes_nothing(self):
        # The plan's slot [100, 200] no longer holds its own item; a long take covers it.
        tl = FakeTimeline({("video", 1): [FakeItem("long", "Long_Take", 0, TEN_MINUTES)]})
        plan = {
            "plan_id": "p1", "kind": "swap", "timeline_name": "Cut",
            "item": {"timeline_start_frame": 100, "timeline_end_frame": 200, "track_index": 1},
            "alternates": [{"resolve_clip_id": "c1", "source_frame_range": [0, 100]}],
        }
        proj = mock.MagicMock()
        proj.GetCurrentTimeline.return_value = tl
        with mock.patch.object(s, "_destructive_versioning_provider",
                               return_value=(mock.Mock(), proj, "/nonexistent-root", "P")), \
             mock.patch.object(s._edit_engine_mod, "load_plan", return_value=plan), \
             mock.patch.object(s, "_find_timeline_by_name", return_value=(tl, 1)), \
             mock.patch.object(s, "_set_current_timeline_checked", return_value=None), \
             mock.patch.object(s, "_edit_engine_capture", return_value={}), \
             mock.patch.object(s, "_edit_engine_track_counts", return_value={}), \
             mock.patch.object(s, "get_resolve", return_value=None), \
             mock.patch.object(s, "_confirm_token_required", return_value=False):
            out = s.edit_engine("execute_swap", {
                "plan_id": "p1", "alternate_index": 0, "inherit_properties": False, "allow_stale": True})
        self.assertEqual(tl.deleted, [])
        self.assertEqual(out["error"]["code"], "PLAN_STALE", out)
        self.assertFalse(out.get("success"))


class SidecarRewriteNeedsConfirmation(unittest.TestCase):
    def setUp(self):
        s._CONFIRM_TOKENS.clear()

    def _tl(self):
        item = FakeItem("v-raw", "A001_C003", 0, 48, media=FakeMediaPoolItem("m", "/media/A001_C003.braw"))
        return FakeTimeline({("video", 1): [item]}), item

    def test_compound_preview_names_item_and_file_and_writes_nothing(self):
        tl, item = self._tl()
        out = _run("timeline_item", "update_sidecar", {"timeline_item_id": "v-raw"}, tl, gate=True)
        self.assertEqual(out.get("status"), "confirmation_required", out)
        self.assertEqual(item.sidecar_updates, 0)
        self.assertEqual(out["preview"]["item"]["name"], "A001_C003")
        self.assertEqual(out["preview"]["item"]["file_path"], "/media/A001_C003.braw")

    def test_compound_control_confirmed_rewrite_runs(self):
        tl, item = self._tl()
        token = _run("timeline_item", "update_sidecar", {"timeline_item_id": "v-raw"}, tl, gate=True)["confirm_token"]
        out = _run("timeline_item", "update_sidecar",
                   {"timeline_item_id": "v-raw", "confirm_token": token}, tl, gate=True)
        self.assertEqual(item.sidecar_updates, 1)
        self.assertTrue(out["success"])

    def test_granular_preview_writes_nothing_then_confirms(self):
        from src.granular import timeline_item as gti
        tl, item = self._tl()
        gti.CONFIRM_TOKENS.tokens.clear()
        world = (mock.Mock(), tl, None)
        with mock.patch.object(gti, "_get_timeline", return_value=world), \
             mock.patch("src.granular.common._get_timeline", return_value=world), \
             mock.patch("src.granular.common._confirm_token_required", return_value=True):
            out = gti.ti_update_sidecar()
            self.assertEqual(out.get("status"), "confirmation_required", out)
            self.assertEqual(item.sidecar_updates, 0)
            self.assertEqual(out["preview"]["item"]["file_path"], "/media/A001_C003.braw")
            done = gti.ti_update_sidecar(confirm_token=out["confirm_token"])
        self.assertEqual(item.sidecar_updates, 1)
        self.assertTrue(done["success"])


class CallShapeGuard(unittest.TestCase):
    """Fails when a new caller deletes or rewrites without binding to a preview."""

    @staticmethod
    def _sources():
        import ast
        import glob
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        paths = [os.path.join(root, "src", "server.py")]
        paths += sorted(glob.glob(os.path.join(root, "src", "granular", "*.py")))
        paths += sorted(glob.glob(os.path.join(root, "src", "utils", "*.py")))
        for path in paths:
            with open(path, "r", encoding="utf-8") as fh:
                yield os.path.relpath(path, root), ast.parse(fh.read())

    @staticmethod
    def _call_name(call):
        import ast
        f = call.func
        if isinstance(f, ast.Name):
            return f.id
        if isinstance(f, ast.Attribute):
            return f.attr
        return None

    def test_internal_lift_callers_pass_the_previewed_list(self):
        import ast
        offenders = []
        for rel, tree in self._sources():
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and self._call_name(node) == "_timeline_lift_range_impl"):
                    continue
                if any(kw.arg == "expected_ids" for kw in node.keywords):
                    continue
                # The public lift_range action passes the caller's own params.
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Name) and node.args[1].id == "p":
                    continue
                offenders.append(f"{rel}:{node.lineno}")
        self.assertEqual(offenders, [], "lift callers must pass expected_ids from a preview")

    def test_every_sidecar_rewrite_spends_a_confirm_token(self):
        import ast
        offenders = []
        for rel, tree in self._sources():
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                names = {self._call_name(c) for c in ast.walk(fn) if isinstance(c, ast.Call)}
                if "UpdateSidecar" not in names:
                    continue
                if not names & {"_consume_confirm_token", "consume"}:
                    offenders.append(f"{rel}:{fn.name}")
        self.assertEqual(offenders, [])

    def test_no_reader_defaults_partial_item_delete_to_true(self):
        import ast
        offenders = []
        for rel, tree in self._sources():
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and self._call_name(node) == "_coerce_bool"):
                    continue
                if len(node.args) < 2 or not (isinstance(node.args[1], ast.Constant) and node.args[1].value is True):
                    continue
                if "allow_partial_item_delete" in ast.dump(node.args[0]) or \
                        "allowPartialItemDelete" in ast.dump(node.args[0]):
                    offenders.append(f"{rel}:{node.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
