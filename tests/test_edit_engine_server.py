"""edit_engine through the tool, against a stand-in that keeps Resolve's placement rules.

What these pin: a plan runs only on the timeline it was made on; a tightened
variant holds everything the plan did not name; a swap deletes nothing until the
replacement is proven; and every refusal leaves the timeline as it was.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from unittest import mock

import src.server as s
from src.utils import analysis_runs, destructive_hook, edit_engine, timeline_brain_db

from tests._edit_world import Clip, Item, Project, Resolve, Timeline, link
from tests.test_edit_engine import EditEngineBase, deep_shot


class EngineCase(EditEngineBase):
    fps = "24"
    default_start = 0

    def setUp(self):
        super().setUp()
        s._CONFIRM_TOKENS.clear()
        analysis_runs._reset_for_test()
        # The report's transcript has speech 0-9.5 s; the clip is 20 s long.
        self._ingest_deep_clip(clip_id="talk", name="talk.mov", path="/media/talk.mov", clip_dir="t-tttttttttttt",
                               shots=[deep_shot(1, 0.0, 20.0, "medium", "Interview.")])
        self.talk, self.cutaway, self.bed, self.recorder, self.alt = (
            Clip("talk"), Clip("cutaway"), Clip("bed", fps=24), Clip("recorder"), Clip("alt"))
        self.project = Project([self.talk, self.cutaway, self.bed, self.recorder, self.alt],
                               fps=self.fps, default_start=self.default_start)
        self.resolve = Resolve(self.project)
        self.tl = self.project.add(Timeline("Cut", "tl-cut", start=self.default_start, fps=self.fps))
        self.archived = []

        def archive(**kw):
            self.archived.append(kw["project"].GetCurrentTimeline().GetName())
            return {"success": True, "archived": True}

        self.gate = False
        for patch in (
            mock.patch.object(s, "resolve", self.resolve),
            mock.patch.object(s, "get_resolve", lambda: self.resolve),
            mock.patch.object(s, "_destructive_versioning_provider",
                              lambda: (self.resolve, self.project, self.root, "Show")),
            mock.patch.object(s, "_confirm_token_required", lambda: self.gate),
            mock.patch.object(destructive_hook, "is_strict_required", return_value=False),
            mock.patch.object(destructive_hook.timeline_versioning, "ensure_versioned_before_mutation",
                              side_effect=archive),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def code(self, out):
        err = out.get("error")
        return err.get("code") if isinstance(err, dict) else out.get("code")

    def interview(self, kind="audio"):
        """20 s of interview on V1 with its own linked sound on A1."""
        base = self.tl.start
        video = self.tl.put("video", 1, Item(self.talk, base, base + 480))
        audio = self.tl.put("audio", 1, Item(self.talk, base, base + 480))
        link(video, audio)
        return video, audio

    def plan(self, action="plan_tighten", **params):
        return s.edit_engine(action, params)

    def run_plan(self, plan, action="execute_tighten", **params):
        return s.edit_engine(action, {"plan_id": plan["plan_id"], **params})

    def variant(self, out):
        return next(t for t in self.project.timelines if t.name == out["variant_timeline"])


# The pause the transcript leaves in the 20 s interview: 9.75 s to 19.75 s.
LIFT = (234, 474)


class TightenCarriesWhatItWasNotAskedToCut(EngineCase):
    def test_control_interview_alone_is_tightened(self):
        self.interview()
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        new = self.variant(out)
        self.assertEqual(new.layout("video", 1), [(0, 234, "talk", 0), (234, 240, "talk", 474)])
        self.assertEqual(new.layout("audio", 1), new.layout("video", 1))
        self.assertTrue(out["readback"]["ranges_verified"])

    def test_unanalysed_cutaway_keeps_its_length_and_its_own_sound(self):
        self.interview()
        self.tl.put("video", 2, Item(self.cutaway, 48, 120, 10))
        self.tl.put("audio", 2, Item(self.bed, 0, 200, 5))
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        new = self.variant(out)
        self.assertEqual(new.layout("video", 2), [(48, 120, "cutaway", 10)])
        self.assertEqual(new.layout("audio", 2), [(0, 200, "bed", 5)])
        self.assertEqual(new.layout("video", 1), [(0, 234, "talk", 0), (234, 240, "talk", 474)])

    def test_music_under_the_pause_blocks_the_cut_and_says_so(self):
        self.interview()
        self.tl.put("audio", 2, Item(self.bed, 0, 480))
        plan = self.plan()
        self.assertFalse(plan["success"], plan)
        self.assertEqual(plan["blocked_lifts"][0]["held_by"][0]["track"], "A2")

    def test_naming_the_music_track_lets_the_cut_through_it(self):
        self.interview()
        self.tl.put("audio", 2, Item(self.bed, 0, 480))
        out = self.run_plan(self.plan(cut_through_tracks=["A2"]))
        self.assertEqual(self.variant(out).layout("audio", 2), [(0, 234, "bed", 0), (234, 240, "bed", 474)])

    def test_external_sound_is_carried_from_its_own_file(self):
        video = self.tl.put("video", 1, Item(self.talk, 0, 480))
        sound = self.tl.put("audio", 1, Item(self.recorder, 0, 480, 100))
        link(video, sound)
        # Quiet on the camera's own track says nothing about the recorder.
        refused = self.plan()
        self.assertFalse(refused["success"], refused)
        self.assertIn("recorder.mov", str(refused["skipped"]))
        self._ingest_deep_clip(clip_id="recorder", name="recorder.mov", path="/media/recorder.mov",
                               clip_dir="r-rrrrrrrrrrrr", shots=[deep_shot(1, 0.0, 30.0, "medium", "Sound.")])
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        heard = self.variant(out).layout("audio", 1)
        self.assertEqual({row[2] for row in heard}, {"recorder"})
        self.assertEqual(heard[0][3], 100)

    def test_what_cannot_be_carried_is_refused_until_it_is_named(self):
        self.interview()
        for label, kind, item in (("V2", "video", Item(self.cutaway, 0, 48, span=4.0)),
                                  ("V3", "video", Item(None, 0, 48)),
                                  ("S1", "subtitle", Item(None, 0, 48))):
            with self.subTest(track=label):
                self.tl.put(kind, int(label[1]), item)
                plan = self.plan()
                self.assertFalse(plan["success"], plan)
                self.assertIn(label, str(plan))
                self.assertTrue(self.plan(leave_out_tracks=[label])["success"])
                self.tl.tracks[kind][int(label[1]) - 1].clear()

    def test_silent_item_gets_no_invented_sound(self):
        self.tl.put("video", 1, Item(self.talk, 0, 480))
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        self.assertEqual(self.variant(out).layout("audio", 1), [])

    def test_unreadable_track_makes_no_plan(self):
        self.interview()
        with mock.patch.object(self.tl, "GetItemListInTrack", return_value=None):
            self.assertEqual(self.code(self.plan()), "TIMELINE_UNREADABLE")

    def test_unreadable_frame_rate_makes_no_plan(self):
        self.interview()
        self.tl.fps = None
        self.assertEqual(self.code(self.plan()), "TIMELINE_FPS_UNREADABLE")

    def test_zero_handles_are_honoured(self):
        self.interview()
        lift = self.plan(handle_seconds=0)["lifts"][0]
        self.assertEqual((lift["timeline_start_frame"], lift["timeline_end_frame"]), (228, 480))

    def test_a_range_resolve_dropped_fails_the_call(self):
        self.interview()
        self.project.pool.reject = lambda info: info["startFrame"] == 474 and info["mediaType"] == 2
        out = self.run_plan(self.plan())
        self.assertFalse(out["success"], out)
        self.assertEqual([(r["track"], r["record_frame"]) for r in out["missing_ranges"]], [("A1", 234)])


class VariantStartsWhereTheNewTimelineStarts(EngineCase):
    default_start = 86400

    def test_source_starting_elsewhere(self):
        self.tl.start = 0
        self.interview()
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        self.assertEqual(self.variant(out).layout("video", 1),
                         [(86400, 86634, "talk", 0), (86634, 86640, "talk", 474)])

    def build(self, **params):
        return s._timeline_create_variant_from_ranges(self.project, self.tl, {
            "name": "New", "ranges": [{"clip_id": "talk", "start_frame": 0, "end_frame": 24},
                                      {"clip_id": "talk", "start_frame": 48, "end_frame": 72}], **params})

    def test_default_positions_follow_the_new_start(self):
        self.tl.start = 0
        self.assertTrue(self.build()["success"])
        self.assertEqual([r[:2] for r in self.project.timelines[-1].layout("video", 1)],
                         [(86400, 86424), (86424, 86448)])

    def test_explicit_frame_before_the_start_is_refused(self):
        out = self.build(record_frame_start=0)
        self.assertEqual(self.code(out), "RECORD_FRAME_BEFORE_START")
        self.assertEqual(self.project.timelines[-1].layout("video", 1), [])

    def test_control_explicit_frame_after_the_start(self):
        self.assertTrue(self.build(record_frame_start=90000)["success"])
        self.assertEqual(self.project.timelines[-1].layout("video", 1)[0][:2], (90000, 90024))


class MixedRates(EngineCase):
    def test_ranges_from_a_faster_source_neither_gap_nor_collide(self):
        self.talk.fps = 60
        s._timeline_create_variant_from_ranges(self.project, self.tl, {
            "name": "New", "ranges": [{"clip_id": "talk", "start_frame": 0, "end_frame": 60},
                                      {"clip_id": "talk", "start_frame": 120, "end_frame": 180}]})
        self.assertEqual([r[:2] for r in self.project.timelines[-1].layout("video", 1)], [(0, 24), (24, 48)])

    def test_selects_follow_each_other_without_gaps(self):
        self.talk.fps = 48
        plan = edit_engine.save_plan(self.root, {"kind": "selects", "timeline_name": "Selects", "clip_infos": [
            {"clip_id": "talk", "start_frame": a, "end_frame": a + 96, "media_type": 1} for a in (0, 200)]})
        out = self.run_plan(plan, "execute_selects")
        self.assertTrue(out["success"], out)
        self.assertEqual([r[:2] for r in self.project.timelines[-1].layout("video", 1)], [(0, 48), (48, 96)])

    def test_tighten_reads_the_item_in_its_own_rate(self):
        self.talk.fps = 48
        self.interview()
        out = self.run_plan(self.plan())
        self.assertTrue(out["success"], out)
        self.assertEqual(self.variant(out).layout("video", 1), [(0, 234, "talk", 0), (234, 240, "talk", 948)])


class PlanFitsItsTimeline(EngineCase):
    def setUp(self):
        super().setUp()
        self.video, self.audio = self.interview()

    def test_change_after_planning_is_refused(self):
        plan = self.plan()
        self.tl.put("video", 2, Item(self.cutaway, 0, 48))
        for params in ({}, {"allow_stale": True}):
            out = self.run_plan(plan, **params)
            self.assertEqual(self.code(out), "PLAN_STALE")
            self.assertEqual(len(self.project.timelines), 1)

    def test_slip_or_speed_change_that_moves_nothing_is_still_a_change(self):
        for change, back in (({"source": 10}, {"source": 0}), ({"span": 12.0}, {"span": None})):
            with self.subTest(change=change):
                plan = self.plan()
                vars(self.video).update(change)
                self.assertEqual(self.code(self.run_plan(plan)), "PLAN_STALE")
                vars(self.video).update(back)

    def test_control_rename_is_not_a_change(self):
        plan = self.plan()
        self.tl.name = "Cut v2"
        self.assertTrue(self.run_plan(plan)["success"])

    def test_another_timeline_with_the_planned_name_is_not_used(self):
        plan = self.plan()
        self.tl.name = "Old"
        other = self.project.add(Timeline("Cut", "tl-other"))
        out = self.run_plan(plan)
        self.assertEqual(out["original_timeline"], "Old")
        self.assertEqual(other.layout("video", 1), [])

    def test_a_plan_saved_without_a_state_needs_the_caller_to_say_so(self):
        plan = edit_engine.load_plan(self.root, self.plan()["plan_id"])
        old = edit_engine.save_plan(self.root, {
            k: v for k, v in plan.items()
            if k not in ("plan_id", "fingerprint", "timeline_uid", "timeline_state", "timeline_state_hash")})
        self.assertEqual(self.code(self.run_plan(old)), "PLAN_UNBOUND")
        self.assertTrue(self.run_plan(old, allow_stale=True)["success"])

    def test_get_plan_does_not_return_a_row_per_item(self):
        plan = self.plan()
        self.assertEqual(s.edit_engine("get_plan", {"plan_id": plan["plan_id"]})["plan"]["timeline_state"], "2 items")


class SwapCase(EngineCase):
    def setUp(self):
        super().setUp()
        # 2 s shot at 100-148 on V1 between two neighbours, own sound on A1.
        self.before = self.tl.put("video", 1, Item(self.cutaway, 0, 100))
        self.target = self.tl.put("video", 1, Item(self.talk, 100, 148, 24, grade="warm"))
        self.after = self.tl.put("video", 1, Item(self.cutaway, 148, 300))
        self.other = self.project.add(Timeline("Other", "tl-other"))

    def sound(self, clip, start=100, end=148, track=1, linked=True, source=24):
        item = self.tl.put("audio", track, Item(clip, start, end, source))
        if linked:
            link(self.target, item)
        return item

    def swap_plan(self, *, alt="alt", frames=(10, 58)):
        reading = s._edit_inventory_mod.read_state(self.tl)
        return edit_engine.save_plan(self.root, {
            "kind": "swap", "timeline_name": "Cut", "timeline_fps": 24.0,
            "item": {"timeline_start_frame": 100, "timeline_end_frame": 148, "track_index": 1,
                     "item_name": "talk.mov", "media_ref": "talk"},
            "alternates": [{"resolve_clip_id": alt, "clip_name": "alt.mov", "source_frame_range": list(frames)}],
            **s._edit_inventory_mod.binding(self.tl, reading)})

    def swap(self, plan=None, **params):
        return self.run_plan(plan or self.swap_plan(), "execute_swap",
                             **{"alternate_index": 0, "inherit_properties": True, **params})

    def assertUntouched(self, out, code):
        self.assertFalse(out.get("success"), out)
        self.assertEqual(self.code(out), code, out)
        self.assertIn(self.target, self.tl.tracks["video"][0])
        self.assertNotIn(self.target, self.tl.deleted)
        self.assertEqual(len(self.tl.tracks["video"]), 1)


class SwapReplacesExactlyOneSlot(SwapCase):
    def test_swap_fills_the_slot_and_leaves_the_neighbours(self):
        sound = self.sound(self.talk)
        out = self.swap()
        self.assertTrue(out["success"], out)
        self.assertEqual(self.tl.layout("video", 1), [
            (0, 100, "cutaway", 0), (100, 148, "alt", 10), (148, 300, "cutaway", 0)])
        self.assertEqual(self.tl.layout("audio", 1), [(100, 148, "alt", 10)])
        self.assertIn(sound, self.tl.deleted)
        self.assertEqual(len(self.tl.tracks["video"]), 1, "temporary track left behind")
        self.assertEqual(out["warnings"], [])

    def test_grade_and_sizing_follow_only_when_asked(self):
        self.target.props["ZoomX"] = 1.5
        for inherit, grade, zoom in ((True, "warm", 1.5), (False, None, None)):
            with self.subTest(inherit=inherit):
                out = self.swap(inherit_properties=inherit)
                self.assertTrue(out["success"], out)
                new = next(i for i in self.tl.tracks["video"][0] if i.start == 100)
                self.assertEqual((new.grade, new.props.get("ZoomX")), (grade, zoom))
                self.tl.tracks["video"][0].remove(new)
                self.tl.tracks["video"][0].append(self.target)

    def test_inheriting_the_look_is_asked_never_assumed(self):
        out = self.swap(inherit_properties=None)
        self.assertUntouched(out, "INHERIT_PROPERTIES_REQUIRED")
        self.assertEqual(self.archived, [])

    def test_external_sound_is_left_in_place(self):
        sound = self.sound(self.recorder)
        out = self.swap()
        self.assertTrue(out["success"], out)
        self.assertEqual(self.tl.tracks["audio"][0], [sound])

    def test_sound_resolve_does_not_call_linked_is_left_in_place(self):
        self.sound(self.talk)
        stranger = self.sound(self.talk, track=2, linked=False)
        self.assertTrue(self.swap()["success"])
        self.assertIn(stranger, self.tl.tracks["audio"][1])

    def test_sound_running_under_the_neighbours_is_not_deleted(self):
        sound = self.sound(self.talk, 80, 200, source=4)
        self.assertUntouched(self.swap(), "LINKED_AUDIO_PAST_SLOT")
        out = self.swap(keep_audio=True)
        self.assertTrue(out["success"], out)
        self.assertIn(sound, self.tl.tracks["audio"][0])

    def test_silent_alternate_does_not_take_the_sound_away(self):
        self.sound(self.talk)
        self.alt.sound = False
        out = self.swap()
        self.assertTrue(out["success"], out)
        self.assertEqual(self.tl.layout("audio", 1), [(100, 148, "talk", 24)])
        self.assertIn("A1", out["warnings"][0])

    def test_missing_alternate(self):
        self.assertUntouched(self.swap(self.swap_plan(alt="gone")), "ALTERNATE_NOT_FOUND")

    def test_alternate_that_cannot_be_placed(self):
        self.project.pool.reject = lambda info: info["mediaPoolItem"] is self.alt
        self.assertUntouched(self.swap(), "SWAP_REHEARSAL_FAILED")

    def test_locked_track(self):
        self.tl.locked.add(("video", 1))
        self.assertUntouched(self.swap(), "TRACK_LOCKED")

    def test_grade_that_will_not_copy(self):
        with mock.patch.object(self.target, "CopyGrades", return_value=False):
            self.assertUntouched(self.swap(), "SWAP_GRADE_FAILED")

    def test_delete_refused(self):
        real = self.tl.DeleteClips
        with mock.patch.object(self.tl, "DeleteClips",
                               side_effect=lambda items, ripple=False: self.target not in items and real(items)):
            self.assertUntouched(self.swap(), "SWAP_DELETE_FAILED")

    def test_failure_after_the_delete_puts_the_shot_back_and_says_where_the_original_is(self):
        # Placed on the temporary track, refused in the slot.
        self.project.pool.reject = lambda info: info["mediaPoolItem"] is self.alt and info["trackIndex"] == 1
        with mock.patch.object(s._timeline_versioning, "list_timeline_versions",
                               return_value=[{"archived_timeline_name": "Cut_v1"}, {"archived_timeline_name": "Cut_v2"}]):
            out = self.swap()
        self.assertFalse(out["success"])
        self.assertEqual(out["code"], "SWAP_APPEND_FAILED")
        self.assertEqual(out["recovery"]["archived_name"], "Cut_v2")
        self.assertTrue(out["recovery"]["original_media_back_in_slot"])
        self.assertIn((100, 148, "talk", 24), self.tl.layout("video", 1))


class SwapActsOnThePlansTimeline(SwapCase):
    def test_plans_timeline_is_archived_and_the_callers_comes_back(self):
        self.project.current = self.other
        out = self.swap()
        self.assertTrue(out["success"], out)
        self.assertEqual(self.archived, ["Cut"])
        self.assertIs(self.project.current, self.other)
        self.assertEqual(self.other.layout("video", 1), [])

    def test_stale_plan_is_refused_before_anything_is_archived(self):
        plan = self.swap_plan()
        self.target.source = 99
        self.project.current = self.other
        self.assertUntouched(self.swap(plan), "PLAN_STALE")
        self.assertEqual(self.archived, [])
        self.assertIs(self.project.current, self.other)

    def test_token_covers_the_items_the_preview_listed(self):
        self.gate = True
        plan = self.swap_plan()
        asked = self.swap(plan)
        self.assertEqual(asked["status"], "confirmation_required", asked)
        self.assertEqual([r["timeline_item_id"] for r in asked["preview"]["would_remove"]], [self.target.uid])
        self.assertEqual(self.archived, [])
        self.assertIn(self.target, self.tl.tracks["video"][0])
        done = self.swap(plan, confirm_token=asked["confirm_token"])
        self.assertTrue(done["success"], done)


class PlanSwapNamesOneItem(SwapCase):
    def test_a_name_on_two_items_is_not_guessed(self):
        out = s.edit_engine("plan_swap", {"item_name": "cutaway.mov"})
        self.assertEqual(self.code(out), "TARGET_AMBIGUOUS")

    def test_start_and_name_must_agree(self):
        out = s.edit_engine("plan_swap", {"item_name": "talk.mov", "timeline_start_frame": 0})
        self.assertIn("not found", str(out["error"]))


class LinkedSound(SwapCase):
    """Resolve's own links decide; media is only a fallback when it reports none at all."""

    def test_linked_to_nothing_means_nothing(self):
        self.sound(self.talk, linked=False)
        self.assertEqual(s._edit_engine_linked_audio_tracks(self.tl, self.target, 100, 148)[0], [])

    def test_external_link_does_not_bring_in_the_camera_track(self):
        self.sound(self.talk, linked=False, track=2)
        self.sound(self.recorder, track=1)
        self.assertEqual(s._edit_engine_linked_audio_tracks(self.tl, self.target, 100, 148)[0], [1])

    def test_control_media_fallback_when_links_cannot_be_read(self):
        self.sound(self.talk, linked=False)
        with mock.patch.object(self.target, "GetLinkedItems", return_value=None):
            self.assertEqual(s._edit_engine_linked_audio_tracks(self.tl, self.target, 100, 148)[0], [1])


class WhatIsMeasuredAndWhere(EngineCase):
    default_start = 86400

    def setUp(self):
        super().setUp()
        self.slices = []

        def strips(_path, start, end, **settings):
            self.slices.append((start, end, settings))
            return [(start + 1.0, start + 2.0)], []

        silence = edit_engine._silence_ripple_mod
        for patch in (mock.patch.object(edit_engine, "_resolve_media_path", lambda _conn, row: "/media/x.mov"),
                      mock.patch.object(silence, "ffmpeg_available", return_value=True),
                      mock.patch.object(silence, "plan_item_silence_strips", side_effect=strips)):
            patch.start()
            self.addCleanup(patch.stop)

    def put_one(self, **over):
        item = Item(self.cutaway, 86400, 86640, 480, **over)
        return self.tl.put("video", 1, item)

    def test_marker_frames_count_from_the_start_of_the_timeline(self):
        self.put_one()
        marker = self.plan("plan_dead_space_markers", threshold_db=-40)["markers"][0]
        self.assertEqual((marker["frame"], marker["timeline_start_frame"]), (24, 86424))

    def test_markers_and_the_ripple_use_the_same_settings(self):
        self.put_one()
        for params in ({}, {"tightness": "tight"}):
            with self.subTest(params=params):
                self.slices.clear()
                self.plan("plan_dead_space_markers", threshold_db=-40, **params)
                self.assertTrue(self.plan("plan_silence_ripple", threshold_db=-40, **params)["success"])
                self.assertEqual(self.slices[0], self.slices[1])

    def test_silence_is_looked_for_at_the_medias_own_rate(self):
        self.cutaway.fps = 48
        self.put_one()
        self.plan("plan_silence_ripple", threshold_db=-40)
        self.assertEqual(self.slices[0][:2], (10.0, 20.0))

    def test_retimed_item_is_not_analysed(self):
        self.put_one(span=20.0)
        out = self.plan("plan_dead_space_markers", threshold_db=-40)
        self.assertEqual((out["markers"], out["analyzed_item_count"]), ([], 0))
        self.assertIn("retimed", out["skipped"][0]["reason"])
        self.assertEqual(self.slices, [])

    def sampled_at(self, action, **params):
        from src.utils import prebalance
        times = []
        with mock.patch.object(prebalance, "measure_frame_levels",
                               side_effect=lambda _path, at: times.append(at) or {"success": False, "error": "x"}):
            self.plan(action, **params)
        return times

    def test_levels_are_measured_in_the_middle_of_the_shot(self):
        for fps, middle in ((24, 25.0), (48, 15.0)):
            with self.subTest(fps=fps):
                self.cutaway.fps = fps
                self.tl.tracks["video"][0].clear()
                self.put_one()
                self.assertEqual(self.sampled_at("plan_prebalance"), [middle])

    def test_levels_of_a_retimed_shot_are_not_measured(self):
        self.put_one(span=20.0)
        self.assertEqual(self.sampled_at("plan_prebalance"), [])


class DropFrameRate(EngineCase):
    fps = "29.97 DF"

    def test_rate_is_read_not_assumed(self):
        self.assertEqual(s._edit_engine_timeline_fps(self.tl), 29.97)

    def test_duration_metric(self):
        self.tl.fps = "29.97 DF"
        self.tl.put("video", 1, Item(self.talk, 0, 2997, fps=29.97))
        self.assertAlmostEqual(s._brain_edits.capture_metric(
            timeline=self.tl, metric=s._brain_edits.METRIC_DURATION_SECONDS), 100.0, places=1)


class EffectsForTheConformLint(EngineCase):
    def effects(self, comps):
        item = self.tl.put("video", 1, Item(self.talk, 0, 48))
        item.GetFusionCompNameList = lambda: comps
        item.GetVersionNameList = lambda _kind: ["Version 1"]
        row = {}
        s._edit_engine_add_conform_fields(item, row)
        return row.get("effects")

    def test_comp_names_are_listed(self):
        self.assertEqual(self.effects(["Composition 1"]), ["Composition 1"])

    def test_a_colour_version_is_not_an_effect(self):
        self.assertIsNone(self.effects([]))


class Labels(unittest.TestCase):
    def test_every_tool_that_can_destroy_is_labelled_so(self):
        preferences_only = {"setup"}
        for tool in destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL:
            if tool not in preferences_only:
                with self.subTest(tool=tool):
                    self.assertTrue(s._annotations_for_tool_name(tool).destructiveHint)

    def test_control_a_read_only_tool_is_not(self):
        self.assertFalse(s._annotations_for_tool_name("knowledge").destructiveHint)


class Takes(unittest.TestCase):
    class Holder:
        def __init__(self, takes=(), selected=0, seeds=False):
            self.takes, self.selected, self.seeds = list(takes), selected, seeds

        def GetTakesCount(self):
            return len(self.takes)

        def GetTakeByIndex(self, index):
            clip = self.takes[index - 1]
            return {"mediaPoolItem": mock.Mock(GetUniqueId=lambda: clip), "startFrame": 0, "endFrame": 9}

        def DeleteTakeByIndex(self, index):
            self.takes.pop(index - 1)
            self.selected -= self.selected > index
            return True

        def GetSelectedTakeIndex(self):
            return self.selected

        def AddTake(self, clip, *_range):
            if self.seeds and not self.takes:
                self.takes.append("own clip")
            self.takes.append(clip.GetUniqueId())
            return True

        def SelectTakeByIndex(self, index):
            self.selected = index
            return index <= len(self.takes)

    def test_the_same_take_is_selected_whether_or_not_the_item_counts_as_take_one(self):
        for seeds in (False, True):
            with self.subTest(seeds=seeds):
                copy = self.Holder(seeds=seeds)
                out = s._replace_item.copy_takes(self.Holder(["a", "b", "c"], selected=2), copy)
                self.assertTrue(out["success"], out)
                self.assertEqual((copy.takes, copy.selected), (["a", "b", "c"], 2))

    def test_a_selection_that_failed_is_reported(self):
        copy = self.Holder()
        copy.SelectTakeByIndex = lambda index: False
        self.assertFalse(s._replace_item.copy_takes(self.Holder(["a"], selected=1), copy)["success"])


if __name__ == "__main__":
    unittest.main()
