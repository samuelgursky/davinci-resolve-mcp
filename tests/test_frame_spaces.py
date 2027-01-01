"""Source frames, record frames, timeline-relative marks and timecode are never mixed up."""

from __future__ import annotations

import unittest
from unittest import mock

import src.server as server
from tests.fake_resolve import FakeResolve

START = 86400


class World(unittest.TestCase):
    rate = "24"
    start = START

    def setUp(self):
        self.resolve = FakeResolve(timeline=None)
        self.project = self.resolve.project
        self.tl = self.project.add_timeline("Cut", start=self.start, fps=self.rate)
        patch = mock.patch.object(server, "get_resolve", return_value=self.resolve)
        patch.start()
        self.addCleanup(patch.stop)

    def clip(self, name, fps, frames=5000):
        clip = self.project.root.add_clip(name, frames=frames)
        clip.properties["FPS"] = str(fps)
        return clip

    def item(self, clip, record, source, count, *, kind="video"):
        """What AppendToTimeline makes of `count` source frames."""
        placed, = self.tl.place({"mediaPoolItem": clip, "startFrame": source, "endFrame": source + count,
                                 "recordFrame": record, "mediaType": 1 if kind == "video" else 2})
        return placed

    def spans(self, kind="video", track=1):
        return [(i.start, i.duration, i.left) for i in self.tl.tracks[kind][track - 1].items]


class MixedRateRebuildTest(World):
    """A 48 fps clip on a 24 fps timeline: 100 source frames last 50."""

    def test_copy_range_keeps_the_length_and_the_place_in_the_source(self):
        self.item(self.clip("fast.mov", 48), START, 200, 100)
        out = server._timeline_copy_range_impl(
            self.project, self.tl, {"start_frame": START + 10, "end_frame": START + 30, "record_frame": START + 500})
        self.assertNotIn("error", out["results"][0])
        self.assertEqual(self.spans()[-1], (START + 500, 20, 220))

    def test_duplicating_an_item_gives_the_same_length(self):
        item = self.item(self.clip("fast.mov", 48), START, 200, 100)
        out, _, err = server._append_and_recover_timeline_item(
            self.project.pool, self.tl, item, track_type="video", dest_track=1, record_frame=START + 500,
            copy_properties=[])
        self.assertIsNone(err)
        self.assertEqual(self.spans()[-1], (START + 500, 50, 200))

    def test_ripple_insert_moves_the_tail_by_what_the_insert_fills(self):
        fast = self.clip("fast.mov", 48)
        self.item(fast, START, 0, 100)
        self.item(fast, START + 50, 300, 60)
        out = server._timeline_ripple_insert_impl(self.project, self.tl, {
            "clip_infos": [{"clip_id": fast.uid, "start_frame": 1000, "end_frame": 1080}], "record_frame": 50,
            "dry_run": True}, resolve=self.resolve)
        self.assertEqual(out["plan"]["shift_frames"], 40)
        self.assertEqual(out["plan"]["inserts"][0]["duration"], 40)
        with mock.patch.object(server, "_confirm_token_required", return_value=False):
            out = server._timeline_ripple_insert_impl(self.project, self.tl, {
                "clip_infos": [{"clip_id": fast.uid, "start_frame": 1000, "end_frame": 1080}], "record_frame": 50,
                "dry_run": False}, resolve=self.resolve)
        self.assertTrue(out["success"], out)
        self.assertEqual(self.spans(), [(START, 50, 0), (START + 50, 40, 1000), (START + 90, 30, 300)])

    def test_sound_whose_only_reader_counts_timeline_frames(self):
        self.resolve.without("TimelineItem.GetSourceStartFrame")
        sound = self.item(self.clip("sound.wav", 48), START, 0, 100, kind="audio")
        sound.left = 10  # GetLeftOffset counts a sound item in timeline frames
        info, err = server._append_clip_info_from_timeline_item(sound, 1, media_type=2, timeline_fps=24)
        self.assertIsNone(err)
        self.assertEqual((info["startFrame"], info["endFrame"]), (20, 120))

    def test_pull_ranges_count_source_frames(self):
        self.item(self.clip("fast.mov", 48), START, 200, 100)
        out = server.timeline("extract_source_frame_ranges", {"handles": 8})
        self.assertEqual(out["occurrences"][0]["source_used_inclusive_end"], 299)
        self.assertEqual(out["occurrences"][0]["source_range_final"], [192, 307])

    def test_the_pull_range_of_a_gap_is_as_long_as_the_gap(self):
        fast = self.clip("fast.mov", 48)
        self.item(fast, START, 200, 100)
        self.item(fast, START + 60, 600, 20)
        out = server.timeline("extract_source_frame_ranges", {"handles": 0})
        self.assertEqual(out["occurrences"][0]["source_range_final"], [180, 319])

    def test_a_retimed_clip_pulls_the_frames_it_plays(self):
        item = self.item(self.clip("half.mov", 24), START, 100, 100)
        item.left = 50  # at 200% GetLeftOffset is halved, the source readers are not
        self.resolve.answer("TimelineItem.GetSourceStartFrame", 100)
        self.resolve.answer("TimelineItem.GetSourceStartTime", 100 / 24)
        self.resolve.answer("TimelineItem.GetSourceEndTime", 300 / 24)
        out = server.timeline("extract_source_frame_ranges", {"handles": 0, "gap_max": 0})
        self.assertEqual(out["occurrences"][0]["source_range_final"], [100, 299])


class SameRateUnchangedTest(World):
    def test_copy_range_and_pull_ranges(self):
        for fps in ("24", None):
            with self.subTest(fps=fps):
                self.setUp()
                clip = self.clip("a.mov", fps or "")
                self.item(clip, START, 200, 100)
                server._timeline_copy_range_impl(self.project, self.tl, {
                    "start_frame": START + 10, "end_frame": START + 30, "record_frame": START + 500})
                self.assertEqual(self.spans()[-1], (START + 500, 20, 210))
                out = server.timeline("extract_source_frame_ranges", {"handles": 8})
                self.assertEqual(out["occurrences"][0]["source_range_final"], [192, 307])


class MarkedRangeTest(World):
    def rng(self, **params):
        return server._range_frames_from_params(self.tl, {"use_mark_in_out": True, **params})

    def test_marks_count_from_the_timeline_start(self):
        self.item(self.clip("a.mov", 24), START, 0, 500)
        self.tl.SetMarkInOut(10, 30)
        self.assertEqual(self.rng(), (START + 10, START + 30, None))
        start, end, items, err = server._collect_timeline_items_in_range(self.tl, {"use_mark_in_out": True})
        self.assertIsNone(err)
        self.assertEqual([(row[3], row[4]) for row in items], [(START + 10, START + 30)])

    def test_marks_past_the_start_frame_of_a_long_timeline_still_count_from_it(self):
        self.item(self.clip("a.mov", 24, frames=200000), START, 0, 200000)
        self.tl.SetMarkInOut(90000, 90100)
        self.assertEqual(self.rng(), (START + 90000, START + 90100, None))

    def test_a_script_may_have_stored_absolute_marks(self):
        self.item(self.clip("a.mov", 24), START, 0, 500)
        self.tl.SetMarkInOut(START + 10, START + 30)
        self.assertEqual(self.rng(), (START + 10, START + 30, None))

    def test_one_mark_is_an_error_not_a_crash(self):
        for marks in ({"video": {"in": 10}}, {"video": {"out": 10}}, {"video": {}}, {"video": {"in": 30, "out": 10}}):
            with self.subTest(marks=marks):
                self.tl.marks = marks
                _, _, _, err = server._collect_timeline_items_in_range(self.tl, {"use_mark_in_out": True})
                self.assertIn("mark", err["error"]["message"].lower())

    def test_frames_passed_by_number_stay_absolute(self):
        self.assertEqual(server._range_frames_from_params(self.tl, {"start_frame": START, "end_frame": START + 5}),
                         (START, START + 5, None))


class RecordFrameTest(World):
    def test_a_negative_frame_is_refused_in_every_mode(self):
        for mode in ("relative", "absolute", "auto"):
            for start in (None, 0, START):
                with self.subTest(mode=mode, start=start):
                    frame, err = server._normalize_record_frame(
                        {"record_frame": -5, "record_frame_mode": mode}, 0, start)
                    self.assertIsNone(frame)
                    self.assertIn("before", err["error"]["message"])

    def test_frame_zero_is_allowed_on_a_timeline_that_starts_there(self):
        self.assertEqual(server._normalize_record_frame(
            {"record_frame": 0, "record_frame_mode": "absolute"}, 0, 0), (0, None))


class DropFrameTimelineTest(World):
    rate = "29.97 DF"
    start = 107892

    def test_a_frame_becomes_the_label_the_timeline_shows(self):
        for frame, label in ((107892, "01:00:00;00"), (107892 + 1800, "01:01:00;02"), (215784, "02:00:00;00")):
            self.assertEqual(server._timeline_frame_id_to_timecode(self.tl, frame), (label, None))

    def test_a_seek_by_frame_lands_on_that_frame(self):
        self.item(self.clip("a.mov", 29.97, frames=200000), self.start, 0, 150000)
        _, err = server._playhead_seek(self.tl, {"frame": 200000})
        self.assertIsNone(err)
        self.assertEqual(self.tl.playhead, 200000)

    def test_the_timeline_decides_not_the_separator_the_caller_typed(self):
        for typed in ("01:01:00;02", "01:01:00:02"):
            self.assertEqual(server._timeline_timecode_to_frame_id(self.tl, typed), (107892 + 1800, None))
            self.assertEqual(server._marker_timecode_to_frame_id(self.tl, typed), (1800, None))

    def test_a_label_this_timeline_skips_is_refused(self):
        frame, err = server._timeline_timecode_to_frame_id(self.tl, "01:01:00:00")
        self.assertIsNone(frame)
        self.assertIn("01:01:00;02", err["error"]["message"])

    def test_the_rate_is_read_where_float_used_to_fail(self):
        self.assertEqual(server._delivery_timeline_fps(self.project), 29.97)
        state = server._snapshot_resolve_state() if hasattr(server, "_snapshot_resolve_state") else None
        if state:
            self.assertEqual(state["timelines"][0]["fps"], 29.97)


class NonDropTimelineTest(World):
    rate = "29.97"
    start = 108000

    def test_a_semicolon_typed_for_a_non_drop_timeline_drops_nothing(self):
        for typed in ("01:01:00;02", "01:01:00:02"):
            self.assertEqual(server._timeline_timecode_to_frame_id(self.tl, typed), (108000 + 1802, None))

    def test_a_frame_label_has_no_semicolon(self):
        self.assertEqual(server._timeline_frame_id_to_timecode(self.tl, 109800), ("01:01:00:00", None))


class SeekTest(World):
    def stuck(self):
        self.resolve.accept_only("Timeline.SetCurrentTimecode")

    def test_a_seek_that_did_not_move_is_an_error_for_every_capture(self):
        self.stuck()
        with mock.patch.object(server.time, "sleep"):
            _, err = server._playhead_seek(self.tl, {"frame": START + 100})
        self.assertEqual(err["error"]["code"], "SEEK_UNCONFIRMED")

    def test_the_thumbnail_is_not_taken_from_a_running_timeline(self):
        self.resolve.page = "color"  # nothing to switch to, so no page guard runs
        moving = {"playing": True, "timecodes": ["01:00:00:00", "01:00:00:05"]}
        with mock.patch.object(server._playback_guard, "playhead_moving", return_value=moving):
            out = server.timeline_markers("get_thumbnail_image", {"frame": START + 100})
        self.assertEqual(out["error"]["code"], "PLAYBACK_ACTIVE")
        self.assertEqual(self.resolve.calls["Timeline.SetCurrentTimecode"], 0)

    def test_an_unreadable_rate_does_not_count_as_confirmed(self):
        self.stuck()
        del self.tl.settings["timelineFrameRate"]
        self.resolve.answer("Timeline.GetStartTimecode", "01:00:00:00")
        self.resolve.answer("Timeline.GetCurrentTimecode", "01:00:00:00")
        with mock.patch.object(server.time, "sleep"):
            landed, err = server._seek_and_confirm(self.tl, "01:00:10:00")
            self.assertIsNone(landed)
            self.assertEqual(err["error"]["code"], "SEEK_UNCONFIRMED")
            out = server._playhead_frame_export(self.project, self.tl, {"timecode": "01:00:10:00"})
        self.assertEqual(out["error"]["code"], "SEEK_UNCONFIRMED")
        self.assertEqual(self.resolve.calls["Project.ExportCurrentFrameAsStill"], 0)

    def test_an_unreadable_rate_still_confirms_by_label(self):
        self.tl.SetCurrentTimecode("01:00:10:00")
        shown = self.tl.GetCurrentTimecode()
        del self.tl.settings["timelineFrameRate"]
        self.stuck()
        self.resolve.answer("Timeline.GetCurrentTimecode", shown)
        self.assertEqual(server._seek_and_confirm(self.tl, "01:00:10:00"), (shown, None))


class ContactSheetFrameTest(World):
    def sampled(self, params, length):
        self.item(self.clip("a.mov", 24, frames=500000), START, 0, length)
        rows, err = server._timeline_contact_sheet_samples(self.tl, params)
        self.assertIsNone(err)
        return [server._marker_display_frame(self.tl, row["frame"]) for row in rows]

    def test_a_marker_past_the_start_frame_of_a_long_timeline(self):
        self.tl.AddMarker(90000, "Blue", "two", "", 1)
        self.assertEqual(self.sampled({}, 200000), [START + 90000])

    def test_a_marker_stored_at_an_absolute_frame_on_a_short_timeline(self):
        self.tl.AddMarker(START + 20, "Blue", "old", "", 1)
        self.assertEqual(self.sampled({}, 500), [START + 20])

    def test_frames_by_number(self):
        for length, given, shown in ((500, 20, START + 20), (500, START + 20, START + 20),
                                     (200000, 90000, START + 90000)):
            with self.subTest(length=length, given=given):
                self.setUp()
                self.assertEqual(self.sampled({"frames": [given]}, length), [shown])


class OpenInViewerTest(World):
    def marks(self, *, fps="24", frames=5000, **params):
        self.shot = self.clip("a.mov", fps, frames=frames)
        self.resolve.answer("MediaPool.SetSelectedClip", True)
        with mock.patch.object(server, "_get_mp", return_value=(None, self.project, self.project.pool, None)):
            return server.media_pool_item("open_in_viewer", {"clip_id": self.shot.uid, "focus_app": False, **params})

    def test_refused_clear_does_not_report_marks_cleared(self):
        self.resolve.answer("MediaPoolItem.GetMarkInOut", {"video": {"in": 24, "out": 30}})
        self.resolve.answer("MediaPoolItem.ClearMarkInOut", False)
        out = self.marks(clear_marks=True)
        self.assertTrue(out["success"])
        self.assertFalse(out["mark_set"]["cleared"])

    def test_a_refused_clear_with_no_marks_left_counts_as_cleared(self):
        self.resolve.answer("MediaPoolItem.ClearMarkInOut", False)
        self.assertTrue(self.marks(clear_marks=True)["mark_set"]["cleared"])
        self.resolve.answer("MediaPoolItem.GetMarkInOut", {"audio": {"in": 24, "out": 30}})
        self.assertTrue(self.marks(clear_marks=True, mark_type="video")["mark_set"]["cleared"])
        self.assertFalse(self.marks(clear_marks=True)["mark_set"]["cleared"])
        self.assertFalse(self.marks(clear_marks=True, mark_type="bogus")["mark_set"]["cleared"])

    def test_a_refused_clear_with_unreadable_marks_is_not_cleared(self):
        self.resolve.answer("MediaPoolItem.ClearMarkInOut", False)
        self.resolve.answer("MediaPoolItem.GetMarkInOut", None)
        self.assertFalse(self.marks(clear_marks=True)["mark_set"]["cleared"])

    def test_clearing_marks_checks_the_requested_kind(self):
        # My brother cleared the video marks on my jump shot but kept the sound of the rim.
        clank = {"in": 24, "out": 30}
        self.resolve.answer("MediaPoolItem.GetMarkInOut", {"audio": clank})
        self.assertTrue(
            self.marks(clear_marks=True, mark_type="video")["mark_set"]["cleared"]
        )
        self.assertFalse(self.marks(clearMarks=True)["mark_set"]["cleared"])

    def test_audio_mark_in_keeps_the_audio_out_point(self):
        clip = self.clip("a.mov", 24)
        clip.SetMarkInOut(10, 300, "video")
        clip.SetMarkInOut(10, 480, "audio")
        with mock.patch.object(self, "clip", return_value=clip):
            out = self.marks(mark_type="audio", mark_in_seconds=5)
        self.assertEqual(clip.marks["video"], {"in": 10, "out": 300})
        self.assertEqual(clip.marks["audio"], {"in": 120, "out": 480})
        self.assertEqual(out["mark_set"]["out_frame"], 480)

    def test_only_a_mark_in_runs_to_the_end_of_the_clip(self):
        out = self.marks(mark_in_seconds=10)
        self.assertEqual((out["mark_set"]["in_frame"], out["mark_set"]["out_frame"]), (240, 4999))

    def test_both_marks_stay_as_they_were(self):
        out = self.marks(mark_in_seconds=10, mark_out_seconds=20)
        self.assertEqual((out["mark_set"]["in_frame"], out["mark_set"]["out_frame"]), (240, 480))

    def test_an_unreadable_rate_sets_no_mark(self):
        out = self.marks(fps="", mark_in_seconds=10)
        self.assertFalse(out["mark_set"]["applied"])
        self.assertEqual(self.shot.marks, {})

    def test_a_fractional_rate(self):
        self.assertEqual(self.marks(fps="29.97 DF", mark_in_seconds=10)["mark_set"]["in_frame"], 300)

    def test_text_that_is_no_number_is_refused_before_anything_moves(self):
        for params in ({"mark_in_seconds": "ten"}, {"mark_out_seconds": "nan"}, {"mark_in_seconds": -1}):
            out = self.marks(**params)
            self.assertIn("seconds", out["error"]["message"])
        self.assertEqual(self.resolve.page, "edit")


class SpecTimelineRateTest(World):
    def ensure(self, fps, name="Cut"):
        executor = server._SpecLiveExecutor.__new__(server._SpecLiveExecutor)
        executor._proj, executor._pm, executor._uid, executor._spec = self.project, self.resolve.manager, None, None
        with mock.patch.object(executor, "_require_project"):
            return executor.ensure_timeline(name, fps)

    def test_a_timeline_already_at_the_rate_is_left_alone(self):
        self.resolve.answer("Timeline.SetSetting", False)  # Resolve refuses the rate once there is content
        self.assertTrue(self.ensure(24.0))
        self.assertEqual(self.resolve.calls["Timeline.SetSetting"], 0)

    def test_another_rate_is_still_asked_for_and_a_refusal_still_fails(self):
        self.resolve.answer("Timeline.SetSetting", False)
        self.assertFalse(self.ensure(25.0))


class ReportedTimeTest(unittest.TestCase):
    def test_times_in_an_analysis_report(self):
        for value, fps, frame in (("01:00:00:12", 29.97, 108012), ("01:00:00;12", 29.97, 107904),
                                  ("01:00:00:12", 23.976, 86412), ("00:00:10:05", 24.0, 245),
                                  ("00:00:12.5", 24.0, 300), ("00:12", 24.0, 288), ("01:00:00", 24.0, 86400),
                                  ("at 3.5s", 24.0, 84), (2.0, 24.0, 48), ("01:00:00:30", 24.0, None),
                                  ({"timecode": "00:00:01;02"}, 29.97, 32)):
            with self.subTest(value=value, fps=fps):
                self.assertEqual(server._media_analysis_time_to_frame(value, fps), frame)

    def test_a_rate_of_nothing_is_passed_over(self):
        for rate in ("0/1", "0/0", 0, "N/A"):
            report = {"technical": {"video": [{"frame_rate": rate, "r_frame_rate": "30000/1001"}]}}
            self.assertEqual(server._media_analysis_report_fps({"fps": None}, report), 30000 / 1001)

    def test_a_proxy_whose_average_rate_is_unknown_is_compared_by_its_base_rate(self):
        probe = {"path": "p.mov", "video": {"avg_frame_rate": "0/0", "r_frame_rate": "25/1"}, "audio": {}}
        self.assertEqual(server._proxy_media_signature(probe)["fps"], 25.0)


if __name__ == "__main__":
    unittest.main()
