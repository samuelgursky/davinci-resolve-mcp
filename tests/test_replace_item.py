"""An original is deleted only when its copy was found on the track and matched.

Moves and source-range replacements work by copying a clip and deleting the
original. Each test makes one step of the copy fail and looks at the track: the
original has to be there. The control tests are the edits that must still work.
"""

import pathlib
import ast
import unittest
from unittest import mock

from src import server as s
from tests.replace_item_fakes import Media, world


def _dressed(tl, media, uid="clip", start=100):
    """A clip carrying everything a move has to carry."""
    item = tl.place(uid, ("video", 1), start, 50, media, source=10)
    item.props.update({"Pan": 12.0, "ZoomX": 1.5})
    item.nodes, item.grade = 3, "the-grade"
    item.markers = {4: {"color": "Red", "name": "note", "note": "n", "duration": 1, "customData": "m4"}}
    item.flags = ["Blue"]
    item.color = "Teal"
    item.enabled = False
    return item


def _move(proj, tl, **params):
    params.setdefault("target_track_index", 2)
    return s._timeline_duplicate_clips_impl(proj, tl, params, delete_sources=True)


class MoveKeepsTheOriginal(unittest.TestCase):
    """One injected failure per step. `copy_properties` is left to its default."""

    def _assert_kept(self, faults, failed_check, *, takes=False, comps=False, copy_gone=True):
        w, proj, tl, _pool, media = world()
        item = _dressed(tl, media)
        if takes:
            item.takes = [(media, 10, 60), (Media(w, "pool-2"), 0, 50)]
            item.selected = 2
        if comps:
            item.comps = ["comp"]
        w.faults.update(faults)
        out = _move(proj, tl, clip_ids=["clip"])
        self.assertEqual(tl.ids(("video", 1)), ["clip"], out)
        self.assertFalse(out["deleted_sources"], out)
        row = out["results"][0]
        self.assertFalse(row["success"], row)
        if failed_check:
            self.assertIn(failed_check, [c["check"] for c in row["failed_checks"]], row)
        if copy_gone:
            self.assertEqual(tl.ids(("video", 2)), [], "the failed copy was left behind")
        return row

    def test_grade_not_copied(self):
        self._assert_kept({"CopyGrades": True}, "grades")

    def test_grade_unreadable_is_unknown_not_fine(self):
        row = self._assert_kept({"GetNodeGraph": True}, "grades")
        self.assertEqual([c["state"] for c in row["failed_checks"]], ["unknown"])

    def test_property_accepted_but_not_stored(self):
        self._assert_kept({"SetProperty": "Pan"}, "properties")

    def test_marker_refused(self):
        self._assert_kept({"AddMarker": 4}, "markers")

    def test_marker_accepted_but_not_stored(self):
        self._assert_kept({"DropMarker": 4}, "markers")

    def test_disabled_state_not_stored(self):
        self._assert_kept({"SetClipEnabled": True}, "enabled")

    def test_flag_refused(self):
        self._assert_kept({"AddFlag": True}, "flags")

    def test_take_refused(self):
        self._assert_kept({"AddTake": True}, "takes", takes=True)

    def test_take_not_selected(self):
        self._assert_kept({"SelectTakeByIndex": True, "auto_take": True}, "takes", takes=True)

    def test_fusion_comp_refused(self):
        self._assert_kept({"ImportFusionComp": True}, "fusion", comps=True)

    def test_copy_at_the_wrong_frame(self):
        self._assert_kept({"shift": 3}, "position")

    def test_copy_of_the_wrong_length(self):
        self._assert_kept({"length": -5}, "duration")

    def test_copy_of_the_wrong_source_range(self):
        self._assert_kept({"source": 7}, "source")

    def test_append_refused(self):
        self._assert_kept({"append": 1}, None)

    def test_copy_without_a_readable_id(self):
        # It is on the track and cannot be addressed, so it cannot be removed either.
        row = self._assert_kept({"null_id": True}, None, copy_gone=False)
        self.assertTrue(row["left_on_timeline"], row)


class MoveStillWorks(unittest.TestCase):
    def test_everything_is_carried_and_the_original_goes(self):
        w, proj, tl, _pool, media = world()
        item = _dressed(tl, media)
        item.takes = [(media, 10, 60), (Media(w, "pool-2"), 0, 50)]
        item.selected = 2
        out = _move(proj, tl, clip_ids=["clip"], record_frame=300)
        self.assertTrue(out["deleted_sources"], out)
        self.assertEqual(tl.ids(("video", 1)), [])
        copy, = tl.tracks[("video", 2)]
        self.assertEqual((copy.start, copy.duration, copy.source), (300, 50, 10))
        self.assertEqual((copy.props["Pan"], copy.grade, copy.enabled), (12.0, "the-grade", False))
        self.assertEqual(copy.markers, item.markers)
        self.assertEqual((copy.flags, copy.color), (["Blue"], "Teal"))
        self.assertEqual((copy.takes, copy.selected), (item.takes, 2))

    def test_a_take_resolve_adds_by_itself_is_taken_out_again(self):
        w, proj, tl, _pool, media = world()
        item = _dressed(tl, media)
        item.takes = [(media, 10, 60), (Media(w, "pool-2"), 0, 50)]
        item.selected = 1
        w.faults["auto_take"] = True
        out = _move(proj, tl, clip_ids=["clip"])
        self.assertTrue(out["deleted_sources"], out)
        copy, = tl.tracks[("video", 2)]
        self.assertEqual((copy.takes, copy.selected), (item.takes, 1))

    def test_an_explicit_property_list_is_the_callers_choice(self):
        w, proj, tl, _pool, media = world()
        _dressed(tl, media)
        w.faults["CopyGrades"] = True
        out = _move(proj, tl, clip_ids=["clip"], copy_properties=["transform"])
        self.assertTrue(out["deleted_sources"], out)
        self.assertEqual(tl.tracks[("video", 2)][0].props["Pan"], 12.0)

    def test_one_bad_clip_does_not_stop_the_good_one(self):
        w, proj, tl, _pool, media = world()
        tl.place("a", ("video", 1), 100, 50, media)
        tl.place("b", ("video", 1), 200, 50, media)
        tl.place("block", ("video", 2), 190, 20, media)
        out = _move(proj, tl, clip_ids=["a", "b"])
        self.assertEqual(tl.ids(("video", 1)), ["b"], out)
        self.assertEqual([row["success"] for row in out["results"]], [True, False])

    def test_sources_are_deleted_in_one_call(self):
        w, proj, tl, _pool, media = world()
        for n in range(5):
            tl.place(f"c{n}", ("video", 1), n * 50, 50, media)
        out = _move(proj, tl, clip_ids=[f"c{n}" for n in range(5)])
        self.assertTrue(out["success"], out)
        self.assertEqual(w.calls["DeleteClips"], 1)


class TheNewClipIsFoundByWhatChanged(unittest.TestCase):
    def test_an_identical_clip_already_there_is_not_the_copy(self):
        w, proj, tl, _pool, media = world()
        tl.place("clip", ("video", 1), 100, 50, media, source=10)
        tl.place("twin", ("video", 2), 100, 50, media, source=10)
        out = _move(proj, tl, clip_ids=["clip"])
        self.assertEqual(tl.ids(("video", 1)), ["clip"], out)
        self.assertEqual(tl.ids(("video", 2)), ["twin"], "a clip the move did not make was touched")
        self.assertNotEqual(out["results"][0].get("timeline_item_id"), "twin")
        self.assertEqual(tl.deleted, [])

    def test_a_returned_id_that_is_not_on_the_track_is_no_copy(self):
        w, proj, tl, pool, media = world()
        tl.place("clip", ("video", 1), 100, 50, media)
        ghost = Media(w)
        ghost.GetUniqueId = lambda: "ghost"
        pool.AppendToTimeline = lambda infos: [ghost]
        out = _move(proj, tl, clip_ids=["clip"])
        self.assertEqual(tl.ids(("video", 1)), ["clip"], out)
        self.assertFalse(out["results"][0]["duplicate_verified"])


class LinkedClips(unittest.TestCase):
    def _linked(self):
        w, proj, tl, pool, media = world(audio=2)
        video = tl.place("v", ("video", 1), 100, 50, media)
        audio = tl.place("a", ("audio", 1), 100, 50, media)
        video.links, audio.links = [audio], [video]
        return w, proj, tl, pool

    def test_a_failed_link_keeps_both_originals(self):
        w, proj, tl, _pool = self._linked()
        w.faults["SetClipsLinked"] = True
        out = _move(proj, tl, clip_ids=["v"], include_linked=True, target_audio_track_index=2)
        self.assertEqual((tl.ids(("video", 1)), tl.ids(("audio", 1))), (["v"], ["a"]), out)
        self.assertEqual((tl.ids(("video", 2)), tl.ids(("audio", 2))), ([], []))

    def test_a_failed_audio_copy_keeps_both_originals(self):
        w, proj, tl, _pool = self._linked()
        w.faults["append"] = 2
        out = _move(proj, tl, clip_ids=["v"], include_linked=True, target_audio_track_index=2)
        self.assertEqual((tl.ids(("video", 1)), tl.ids(("audio", 1))), (["v"], ["a"]), out)
        self.assertEqual(tl.ids(("video", 2)), [])

    def test_linked_audio_moves_with_the_picture(self):
        _w, proj, tl, _pool = self._linked()
        out = _move(proj, tl, clip_ids=["v"], include_linked=True, target_audio_track_index=2)
        self.assertTrue(out["deleted_sources"], out)
        video, = tl.tracks[("video", 2)]
        audio, = tl.tracks[("audio", 2)]
        self.assertEqual(video.links, [audio])
        self.assertEqual((tl.ids(("video", 1)), tl.ids(("audio", 1))), ([], []))

    def test_unnamed_linked_audio_refuses_before_anything_is_placed(self):
        _w, proj, tl, pool = self._linked()
        out = _move(proj, tl, clip_ids=["v"])
        self.assertEqual(out["error"]["code"], "LINKED_ITEMS_NOT_INCLUDED", out)
        self.assertEqual(pool.appends, [])

    def test_the_picture_alone_moves_when_the_caller_says_so(self):
        _w, proj, tl, _pool = self._linked()
        out = _move(proj, tl, clip_ids=["v"], include_linked=False)
        self.assertTrue(out["deleted_sources"], out)
        self.assertEqual(tl.ids(("audio", 1)), ["a"])


class DeletingTheOriginalFails(unittest.TestCase):
    def _run(self, delete_faults, audio=False):
        w, proj, tl, _pool, media = world(audio=2)
        video = tl.place("v", ("video", 1), 100, 50, media)
        params = {"clip_ids": ["v"]}
        if audio:
            linked = tl.place("a", ("audio", 1), 100, 50, media)
            video.links, linked.links = [linked], [video]
            params.update(include_linked=True, target_audio_track_index=2)
        tl.delete_faults = list(delete_faults)
        return tl, _move(proj, tl, **params)

    def test_nothing_deleted_takes_the_copy_out(self):
        tl, out = self._run(["refuse", "refuse"])
        self.assertEqual((tl.ids(("video", 1)), tl.ids(("video", 2))), (["v"], []), out)
        self.assertFalse(out["deleted_sources"])

    def test_a_copy_that_cannot_be_removed_is_named(self):
        tl, out = self._run(["refuse"] * 4)
        self.assertEqual(tl.ids(("video", 1)), ["v"])
        left, = out["results"][0]["left_on_timeline"]
        self.assertEqual((left["track"], left["start"]), ("video:2", 100))

    def test_half_deleted_keeps_the_copies(self):
        tl, out = self._run(["partial", "refuse"], audio=True)
        # One original is gone: its copy is the only one left, so both copies stay.
        self.assertEqual(len(tl.ids(("video", 2))), 1, out)
        self.assertEqual(len(tl.ids(("audio", 2))), 1, out)
        self.assertEqual(len(out["results"][0]["left_on_timeline"]), 2)


class ClipsThatCannotBeRebuiltFaithfully(unittest.TestCase):
    def test_a_retimed_clip_stays(self):
        w, proj, tl, pool, media = world()
        item = tl.place("fast", ("video", 1), 100, 50, media, source=0)
        item.GetSourceStartTime = lambda: 0.0
        item.GetSourceEndTime = lambda: 100 / 24.0  # 100 source frames in 50
        out = _move(proj, tl, clip_ids=["fast"])
        self.assertEqual(tl.ids(("video", 1)), ["fast"], out)
        self.assertEqual(pool.appends, [])
        self.assertIn("speed", str(out["results"][0]["error"]).lower())

    def test_a_clip_at_another_rate_still_moves(self):
        w, proj, tl, pool, _media = world()
        media = Media(w, "pool-12", fps="12")
        item = tl.place("slow", ("video", 1), 100, 50, media, source=0)
        item.GetSourceStartTime = lambda: 0.0
        item.GetSourceEndTime = lambda: 25 / 12.0
        real = pool.AppendToTimeline

        def append(infos):
            placed = real(infos)
            placed[0].duration = (infos[0]["endFrame"] - infos[0]["startFrame"]) * 2
            return placed

        pool.AppendToTimeline = append
        out = _move(proj, tl, clip_ids=["slow"])
        self.assertTrue(out["deleted_sources"], out)
        self.assertEqual(tl.tracks[("video", 2)][0].duration, 50)


class SlipKeepsTheOriginal(unittest.TestCase):
    def _slip(self, faults=None, prepare=None, **params):
        w, proj, tl, pool, media = world(video=1)
        item = _dressed(tl, media)
        w.faults.update(faults or {})
        if prepare:
            prepare(w, tl, item)
        params = {"timeline_item_id": "clip", "source_start": 40, **params}
        with mock.patch.object(s, "_confirm_token_required", return_value=False), \
             mock.patch.object(s, "_playback_refusal", return_value=None):
            return tl, pool, s._timeline_replace_source_range_impl(proj, tl, params)

    def test_every_failed_copy_step_keeps_it_and_clears_the_temporary_track(self):
        for faults in ({"CopyGrades": True}, {"GetNodeGraph": True}, {"SetProperty": "Pan"},
                       {"AddMarker": 4}, {"AddFlag": True}, {"SetClipEnabled": True},
                       {"append": 1}, {"shift": 3}, {"source": 2}):
            with self.subTest(faults=faults):
                tl, _pool, out = self._slip(faults)
                self.assertIn("error", out)
                self.assertEqual(tl.ids(("video", 1)), ["clip"], out)
                self.assertNotIn(("video", 2), tl.tracks)

    def test_a_refused_delete_keeps_it(self):
        def prepare(_w, tl, _item):
            tl.delete_faults = ["refuse", "refuse"]
        tl, _pool, out = self._slip(prepare=prepare)
        self.assertEqual(out["error"]["code"], "SLIP_DELETE_FAILED")
        self.assertEqual(tl.ids(("video", 1)), ["clip"])
        self.assertNotIn(("video", 2), tl.tracks)

    def test_a_failed_final_copy_leaves_the_checked_one_and_says_where(self):
        for second in ({"append": 2},):
            tl, _pool, out = self._slip(second)
            self.assertEqual(out["error"]["code"], "SLIP_FINAL_APPEND_FAILED")
            kept, = tl.tracks[("video", 2)]
            self.assertEqual(out["error"]["state"]["recovery"],
                             {"temp_track": 2, "temp_item_id": kept.uid})
            self.assertEqual((kept.start, kept.duration, kept.source, kept.grade), (100, 50, 40, "the-grade"))

    def test_the_original_is_never_taken_for_its_own_replacement(self):
        def prepare(_w, tl, _item):
            # Answers True and deletes nothing, once.
            real = tl.DeleteClips
            state = {"first": True}

            def delete(items, ripple=False):
                if state["first"]:
                    state["first"] = False
                    return True
                return real(items, ripple)
            tl.DeleteClips = delete
        tl, _pool, out = self._slip(prepare=prepare)
        self.assertIn("error", out)
        self.assertEqual(tl.ids(("video", 1)), ["clip"])

    def test_a_temporary_copy_that_stays_does_not_cost_the_new_clip(self):
        def prepare(_w, tl, _item):
            tl.delete_faults = [None, "refuse", "refuse"]
        tl, _pool, out = self._slip(prepare=prepare)
        self.assertTrue(out["success"], out)
        self.assertEqual(len(tl.ids(("video", 1))), 1)
        self.assertEqual(out["left_on_timeline"][0]["track"], "video:2")

    def test_takes_are_refused_before_anything_changes(self):
        def prepare(_w, _tl, item):
            item.takes = [(item.media, 0, 50)]
        tl, pool, out = self._slip(prepare=prepare)
        self.assertEqual(out["error"]["code"], "SLIP_BLOCKED")
        self.assertIn("take(s)", out["error"]["message"])
        self.assertEqual(pool.appends, [])

    def test_a_source_end_of_another_length_is_refused(self):
        _tl, pool, out = self._slip(source_end=70)
        self.assertEqual(out["error"]["code"], "SLIP_BLOCKED")
        self.assertEqual(pool.appends, [])

    def test_a_slip_still_carries_everything(self):
        for extra in ({}, {"source_end": 90}):
            tl, _pool, out = self._slip(**extra)
            self.assertTrue(out["verified"], out)
            clip, = tl.tracks[("video", 1)]
            self.assertEqual((clip.start, clip.duration, clip.source), (100, 50, 40))
            self.assertEqual((clip.grade, clip.props["Pan"], clip.enabled, clip.color),
                             ("the-grade", 12.0, False, "Teal"))
            self.assertIn(4, clip.markers)
            self.assertNotIn(("video", 2), tl.tracks)


class InPointUnits(unittest.TestCase):
    def test_an_audio_offset_counted_in_timeline_frames_becomes_media_frames(self):
        item = mock.Mock(spec=["GetLeftOffset"])
        item.GetLeftOffset.return_value = 24
        self.assertEqual(s._source_start_in_media_frames(item, 2, 48, 24), 48)
        self.assertEqual(s._source_start_in_media_frames(item, 1, 48, 24), 24)

    def test_a_variant_with_fewer_items_than_planned_is_short(self):
        full = {"planned_video_ranges": 2, "variant_video_items": 2,
                "planned_audio_ranges": 1, "variant_audio_items": 1}
        self.assertFalse(s._variant_is_short(full))
        self.assertFalse(s._variant_is_short({**full, "variant_audio_items": None}))
        self.assertTrue(s._variant_is_short({**full, "variant_video_items": 1}))


class SwapKeepsTheOldItem(unittest.TestCase):
    def _swap(self, faults=None, clip="alt", delete_faults=()):
        w, proj, tl, pool, media = world(video=1)
        tl.place("clip", ("video", 1), 100, 50, media)
        pool.clips = [media, Media(w, "alt")]
        w.faults.update(faults or {})
        tl.delete_faults = list(delete_faults)
        plan = {
            "plan_id": "p1", "kind": "swap", "timeline_name": "Cut",
            "item": {"timeline_start_frame": 100, "timeline_end_frame": 150, "track_index": 1},
            "alternates": [{"resolve_clip_id": clip, "source_frame_range": [20, 70], "clip_name": clip}],
        }
        with mock.patch.object(s, "_destructive_versioning_provider",
                               return_value=(mock.Mock(), proj, "/nonexistent-root", "P")), \
             mock.patch.object(s._edit_engine_mod, "load_plan", return_value=plan), \
             mock.patch.object(s._edit_engine_mod, "mark_plan_executed"), \
             mock.patch.object(s._brain_edits, "log_brain_edit"), \
             mock.patch.object(s, "_find_timeline_by_name", return_value=(tl, 1)), \
             mock.patch.object(s, "_set_current_timeline_checked", return_value=None), \
             mock.patch.object(s, "_edit_engine_capture", return_value={}), \
             mock.patch.object(s, "get_resolve", return_value=None), \
             mock.patch.object(s, "_confirm_token_required", return_value=False):
            return tl, s.edit_engine("execute_swap", {
                "plan_id": "p1", "alternate_index": 0, "inherit_properties": False,
                "allow_stale": True})

    def test_a_replacement_that_cannot_be_placed_leaves_it(self):
        for kwargs in ({"clip": "gone"}, {"faults": {"append": 1}}, {"faults": {"shift": 5}},
                       {"faults": {"source": 3}}, {"delete_faults": ["refuse", "refuse"]}):
            with self.subTest(**kwargs):
                tl, out = self._swap(**kwargs)
                self.assertEqual(tl.ids(("video", 1)), ["clip"], out)
                self.assertFalse(out.get("success"))
                self.assertNotIn(("video", 2), tl.tracks)

    def test_a_failure_after_the_delete_puts_the_old_shot_back(self):
        tl, out = self._swap({"append": 2})
        self.assertFalse(out["success"])
        back, = tl.tracks[("video", 1)]
        self.assertEqual((back.media.uid, back.start, back.duration), ("pool-1", 100, 50))
        self.assertTrue(out["recovery"]["original_media_back_in_slot"])

    def test_a_final_copy_on_other_frames_puts_the_old_shot_back(self):
        tl, out = self._swap({"source_on_append": {2: 3}})
        self.assertFalse(out["success"])
        back, = tl.tracks[("video", 1)]
        self.assertEqual((back.media.uid, back.start, back.duration), ("pool-1", 100, 50))

    def test_a_swap_still_swaps(self):
        tl, out = self._swap()
        self.assertTrue(out["success"], out)
        clip, = tl.tracks[("video", 1)]
        self.assertEqual((clip.media.uid, clip.start, clip.duration, clip.source), ("alt", 100, 50, 20))
        self.assertNotIn(("video", 2), tl.tracks)


class RangeCopyChecksBeforeItClears(unittest.TestCase):
    def _overwrite(self, tl, proj, **params):
        params = {"start_frame": 0, "end_frame": 50, "record_frame": 1000, "track_indices": [1], **params}
        return s._timeline_copy_range_impl(proj, tl, params, overwrite=True)

    def _world(self, media_for_source=True, **kwargs):
        _w, proj, tl, pool, media = world(**kwargs)
        tl.place("src", ("video", 1), kwargs.get("start", 0), 50, media if media_for_source else None)
        tl.place("dest", ("video", 1), 1000, 50, media)
        return proj, tl, pool

    def test_a_source_that_cannot_be_copied_leaves_the_destination(self):
        proj, tl, pool = self._world()
        tl.tracks[("video", 1)][0].GetMediaPoolItem = lambda: None
        out = self._overwrite(tl, proj)
        self.assertIn("error", out)
        self.assertEqual(tl.ids(("video", 1)), ["src", "dest"])
        self.assertEqual(pool.appends, [])

    def test_a_destination_track_that_does_not_exist_is_refused(self):
        proj, tl, pool = self._world()
        out = self._overwrite(tl, proj, target_track_index=7)
        self.assertIn("error", out)
        self.assertEqual((tl.deleted, pool.appends), ([], []))

    def test_a_refused_append_is_not_a_success(self):
        proj, tl, pool = self._world()
        tl.world.faults["append"] = 1
        self.assertFalse(self._overwrite(tl, proj)["success"])

    def test_an_overwrite_still_overwrites(self):
        proj, tl, _pool = self._world()
        out = self._overwrite(tl, proj)
        self.assertTrue(out["success"], out)
        self.assertEqual(tl.deleted, ["dest"])
        self.assertEqual([i.start for i in tl.GetItemListInTrack("video", 1)], [0, 1000])


class RippleInsertReportsWhatItDid(unittest.TestCase):
    def _insert(self, *, faults=None, delete_faults=(), enabled=True):
        w, proj, tl, pool, media = world(video=1)
        pool.clips = [media]
        tl.place("head", ("video", 1), 0, 50, media)
        tl.place("tail-1", ("video", 1), 50, 50, media, source=5).enabled = enabled
        tl.place("tail-2", ("video", 1), 100, 50, media, source=9)
        w.faults.update(faults or {})
        tl.delete_faults = list(delete_faults)
        with mock.patch.object(s, "_confirm_token_required", return_value=False):
            return tl, s._timeline_ripple_insert_impl(proj, tl, {
                "clip_infos": [{"clip_id": media.uid, "start_frame": 0, "end_frame": 20}],
                "record_frame": 50, "dry_run": False})

    def test_a_disabled_clip_comes_back_disabled(self):
        tl, out = self._insert(enabled=False)
        self.assertTrue(out["success"], out)
        shifted = next(i for i in tl.tracks[("video", 1)] if i.start == 70)
        self.assertFalse(shifted.enabled)

    def test_a_shifted_clip_on_other_frames_is_not_a_success(self):
        _tl, out = self._insert(faults={"source": 2})
        self.assertFalse(out["success"])

    def test_a_half_done_delete_is_not_called_unchanged(self):
        tl, out = self._insert(delete_faults=["partial", "refuse"])
        self.assertEqual(tl.ids(("video", 1)), ["head", "tail-2"])
        self.assertNotIn("is unchanged", out["error"]["remediation"])
        self.assertEqual([r["clip_id"] for r in out["error"]["state"]["deleted_items"]], ["tail-1"])

    def test_a_refused_delete_says_nothing_changed(self):
        _tl, out = self._insert(delete_faults=["refuse", "refuse"])
        self.assertIn("is unchanged", out["error"]["remediation"])


class BatchesAreAllOrNothing(unittest.TestCase):
    def test_a_missing_id_refuses_the_move(self):
        w, proj, tl, pool, media = world()
        tl.place("a", ("video", 1), 100, 50, media)
        for delete in (True, False):
            out = s._timeline_duplicate_clips_impl(
                proj, tl, {"clip_ids": ["a", "gone"], "target_track_index": 2}, delete_sources=delete)
            self.assertEqual(out["error"]["code"], "CLIP_NOT_FOUND")
            self.assertEqual(out["error"]["state"]["unresolved_clip_ids"], ["gone"])
        self.assertEqual(pool.appends, [])

    def test_the_same_id_twice_is_one_move(self):
        w, proj, tl, pool, media = world()
        tl.place("a", ("video", 1), 100, 50, media)
        out = _move(proj, tl, clip_ids=["a", "a"])
        self.assertEqual((len(out["results"]), len(pool.appends)), (1, 1))

    def _timeline_tool(self, action, params):
        w, proj, tl, _pool, media = world()
        tl.place("a", ("video", 1), 100, 50, media)
        tl.place("b", ("video", 1), 200, 50, media)
        tl.CreateCompoundClip = mock.Mock(return_value=True)
        tl.CreateFusionClip = mock.Mock(return_value=True)
        tl.SetClipsLinked = mock.Mock(side_effect=tl.SetClipsLinked)
        with mock.patch.object(s, "_check", return_value=(mock.Mock(), proj, None)), \
             mock.patch.object(s, "get_resolve", return_value=None), \
             mock.patch.object(s, "_confirm_token_required", return_value=False):
            return tl, s.timeline(action, params)

    BATCHES = {
        "delete_clips": {},
        "set_clips_linked": {"linked": True},
        "create_compound_clip": {},
        "create_fusion_clip": {},
    }

    def test_a_missing_id_refuses_every_batch_action(self):
        for action, extra in self.BATCHES.items():
            for ids in (["a", "gone"], [], "a"):
                with self.subTest(action=action, ids=ids):
                    tl, out = self._timeline_tool(action, {"clip_ids": ids, **extra})
                    self.assertIn("error", out)
                    self.assertEqual(tl.deleted, [])
                    for call in (tl.CreateCompoundClip, tl.CreateFusionClip, tl.SetClipsLinked):
                        call.assert_not_called()

    def test_a_complete_batch_still_runs(self):
        for action, extra in self.BATCHES.items():
            with self.subTest(action=action):
                _tl, out = self._timeline_tool(action, {"clip_ids": ["a", "b"], **extra})
                self.assertTrue(out.get("success"), out)

    def test_a_record_frame_before_the_timeline_starts_is_refused(self):
        w, proj, tl, pool, media = world(start=86400)
        tl.place("a", ("video", 1), 86500, 50, media)
        out = _move(proj, tl, clip_ids=["a"], record_frame=100)
        self.assertEqual(tl.ids(("video", 1)), ["a"], out)
        self.assertEqual(pool.appends, [])


class CallShapeGuard(unittest.TestCase):
    """A function that places a copy and deletes has to go through the shared sequence."""

    PLACES = {"AppendToTimeline", "_guarded_append", "_slip_append", "_append_and_recover_timeline_item",
              "AddMarker", "_add_marker"}
    DELETES = {"DeleteClips", "_timeline_delete_clips_verified", "_timeline_lift_range_impl",
               "DeleteMarkerAtFrame", "DeleteMarkersByColor", "DeleteMarkerByCustomData"}
    SETTLES = {"settle", "_settle_timeline_replacements", "move_markers", "replace_by_custom_data"}
    ALLOWED = {
        # Take out a copy of their own that landed wrong, never an original.
        "_append_and_recover_timeline_item", "_slip_append",
        # Every later clip has to leave before any can come back one insert
        # further right, so no copy can exist first; it reads the result back.
        "_timeline_ripple_insert_impl",
        # The caller asks for the destination to be cleared; every copy is
        # checked for feasibility before that.
        "_timeline_copy_range_impl",
        # Tool entry points: one branch adds, another deletes.
        "timeline", "media_pool", "media_pool_item_markers", "timeline_markers", "timeline_item_markers",
    }

    @staticmethod
    def _calls(node):
        calls = [c for c in ast.walk(node) if isinstance(c, ast.Call)]
        names = {c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", None) for c in calls}
        # `_write(obj, "DeleteMarkerAtFrame", ...)` is that call too.
        return names | {c.args[1].value for c in calls if getattr(c.func, "id", None) in ("_write", "_took")
                        and len(c.args) > 1 and isinstance(c.args[1], ast.Constant)}

    def _offends(self, node):
        calls = self._calls(node)
        return bool(calls & self.PLACES and calls & self.DELETES and not calls & self.SETTLES)

    @staticmethod
    def _functions():
        root = pathlib.Path(s.__file__).resolve().parent
        for path in [root / "server.py", *sorted((root / "granular").glob("*.py")),
                     *sorted((root / "utils").glob("*.py"))]:
            if path.name == "probe_catalogue.py":
                continue  # marks and unmarks its own disposable clips
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield path.name, node

    def test_copy_then_delete_goes_through_settle(self):
        self.assertEqual([f"{name}:{node.name}" for name, node in self._functions()
                          if self._offends(node) and node.name not in self.ALLOWED], [])

    def test_timeline_clips_are_deleted_in_one_place(self):
        found = {f"{name}:{node.name}" for name, node in self._functions() for call in ast.walk(node)
                 if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                 and call.func.attr == "DeleteClips" and getattr(call.func.value, "id", None) != "mp"}
        self.assertEqual(found, {
            "server.py:_delete_with_readback", "server.py:_timeline_delete_clips_checked"})

    def test_the_guard_sees_an_offender_and_passes_a_settled_one(self):
        place = "def f(tl, mp):\n    mp.AppendToTimeline([])\n"
        self.assertTrue(self._offends(ast.parse(place + "    tl.DeleteClips([], False)\n")))
        self.assertFalse(self._offends(ast.parse(place + "    settle([], tl.DeleteClips([]))\n")))


if __name__ == "__main__":
    unittest.main()
