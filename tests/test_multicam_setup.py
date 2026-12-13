import unittest

from src.server import _setup_multicam_timeline
from src.utils.multicam import build_multicam_setup_plan


class MediaPoolItemStub:
    def __init__(self, item_id, name, props=None):
        self.item_id = item_id
        self.name = name
        self.props = props or {}

    def GetUniqueId(self):
        return self.item_id

    def GetName(self):
        return self.name

    def GetClipProperty(self, key=""):
        if not key:
            return dict(self.props)
        return self.props.get(key, "")


class FolderStub:
    def __init__(self, clips=None, subfolders=None):
        self.clips = clips or []
        self.subfolders = subfolders or []

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return self.subfolders


def find_clip(folder, clip_id):
    for clip in folder.GetClipList():
        if clip.GetUniqueId() == clip_id:
            return clip
    for subfolder in folder.GetSubFolderList():
        found = find_clip(subfolder, clip_id)
        if found:
            return found
    return None


class TimelineItemStub:
    def __init__(self, item_id, name):
        self.item_id = item_id
        self.name = name

    def GetUniqueId(self):
        return self.item_id

    def GetName(self):
        return self.name


class TimelineStub:
    def __init__(self, name):
        self.name = name
        self.track_counts = {"video": 1, "audio": 1, "subtitle": 0}
        self.track_names = {}
        self.start_timecode = None

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return "timeline-1"

    def GetStartFrame(self):
        return 108000

    def SetStartTimecode(self, timecode):
        self.start_timecode = timecode
        return True

    def GetTrackCount(self, track_type):
        return self.track_counts.get(track_type, 0)

    def AddTrack(self, track_type, options=None):
        self.track_counts[track_type] = self.track_counts.get(track_type, 0) + 1
        return True

    def SetTrackName(self, track_type, track_index, name):
        self.track_names[(track_type, track_index)] = name
        return True


class MediaPoolStub:
    def __init__(self, root):
        self.root = root
        self.timeline = None
        self.appended = []

    def GetRootFolder(self):
        return self.root

    def CreateEmptyTimeline(self, name):
        self.timeline = TimelineStub(name)
        return self.timeline

    def AppendToTimeline(self, clip_infos):
        self.appended = list(clip_infos)
        return [
            TimelineItemStub(f"item-{index + 1}", row["mediaPoolItem"].GetName())
            for index, row in enumerate(clip_infos)
        ]


class ProjectStub:
    def __init__(self, switch_succeeds=True):
        self.current_timeline = None
        self.switch_succeeds = switch_succeeds

    def SetCurrentTimeline(self, timeline):
        # Resolve reports the switch with a bare bool and does not move the
        # current timeline when it fails, which is what the False case models.
        if not self.switch_succeeds:
            return False
        self.current_timeline = timeline
        return True

    def GetCurrentTimeline(self):
        return self.current_timeline


class MulticamSetupTests(unittest.TestCase):
    def setUp(self):
        self.clip_a = MediaPoolItemStub("a", "A001.mov", {"Frames": "48", "FPS": "24", "Start TC": "01:00:05:00"})
        self.clip_b = MediaPoolItemStub("b", "B001.mov", {"Frames": "72", "FPS": "24", "Start TC": "01:00:10:00"})
        self.root = FolderStub([self.clip_a, self.clip_b])

    def test_plan_stacks_clip_ids_one_angle_per_video_track(self):
        plan, err = build_multicam_setup_plan(
            self.root,
            {"name": "MC Prep", "clip_ids": ["a", "b"]},
            find_clip,
        )

        self.assertIsNone(err)
        self.assertTrue(plan["success"])
        self.assertEqual(plan["max_video_track"], 2)
        self.assertEqual([row["track_index"] for row in plan["append_rows"]], [1, 2])
        self.assertEqual([row["media_type"] for row in plan["append_rows"]], [1, 1])
        self.assertEqual(plan["append_rows"][0]["end_frame"], 48)

    def test_source_timecode_sync_offsets_from_timeline_start_timecode(self):
        plan, err = build_multicam_setup_plan(
            self.root,
            {
                "clip_ids": ["a", "b"],
                "sync_mode": "source_timecode",
                "timeline_start_timecode": "01:00:00:00",
            },
            find_clip,
        )

        self.assertIsNone(err)
        self.assertEqual([row["record_frame"] for row in plan["append_rows"]], [120, 240])

    def _records(self, clips, **params):
        plan, err = build_multicam_setup_plan(
            FolderStub(clips),
            {"angles": [{"clip_id": clip.item_id} for clip in clips], "sync_mode": "source_timecode", **params},
            find_clip,
        )
        self.assertIsNone(err)
        return [row["record_frame"] for row in plan["append_rows"]]

    @staticmethod
    def _clip(item_id, fps, start_tc):
        return MediaPoolItemStub(item_id, f"{item_id}.mov", {"Frames": "100", "FPS": fps, "Start TC": start_tc})

    def test_same_rate_timecode_placement_keeps_its_values(self):
        # Values recorded from the version that counted at each clip's rate.
        expected = {
            "23.976": ("01:00:05:12", "14:30:00:00", [132, 1166400]),
            "24": ("01:00:05:12", "14:30:00:00", [132, 1166400]),
            "25": ("01:00:05:12", "14:30:00:00", [137, 1215000]),
            "29.97": ("01:00:05:12", "14:30:00:00", [162, 1458000]),
            "59.94": ("01:00:05:12", "14:30:00:00", [312, 2916000]),
        }
        for fps, (tc_a, tc_b, frames) in expected.items():
            with self.subTest(fps=fps):
                clips = [self._clip("a", fps, tc_a), self._clip("b", fps, tc_b)]
                self.assertEqual(self._records(clips), frames)
                self.assertEqual(self._records(clips, timeline_frame_rate=fps), frames)
        drop = [self._clip("a", "29.97", "01:00:05;12"), self._clip("b", "29.97", "02:00:00;00")]
        self.assertEqual(self._records(drop, timeline_start_timecode="01:00:00;00"), [162, 107892])

    def test_drop_frame_clips_start_from_the_label_not_108_frames_before_it(self):
        for fps, frames in (("29.97", [150, 107892]), ("59.94", [300, 215784])):
            with self.subTest(fps=fps):
                clips = [self._clip("a", fps, "01:00:05;00"), self._clip("b", fps, "02:00:00;00")]
                self.assertEqual(self._records(clips, timeline_start_timecode="01:00:00:00"), frames)

    def test_a_timeline_start_drop_frame_skips_is_still_usable(self):
        clips = [self._clip("a", "29.97", "01:05:10;00")]
        self.assertEqual(self._records(clips, timeline_start_timecode="01:05:00:00"), [298])

    def test_equal_timecode_lands_together_at_every_rate_pair(self):
        rates = [("23.976", ":"), ("24", ":"), ("25", ":"), ("29.97", ":"), ("29.97", ";"), ("59.94", ":"), ("59.94", ";")]
        for fps_a, sep_a in rates:
            for fps_b, sep_b in rates:
                for timeline_rate in ("23.976", "24", "25", "29.97", "59.94"):
                    with self.subTest(a=fps_a + sep_a, b=fps_b + sep_b, timeline=timeline_rate):
                        clips = [
                            self._clip("a", fps_a, f"14:30:10{sep_a}00"),
                            self._clip("b", fps_b, f"14:30:10{sep_b}00"),
                        ]
                        first, second = self._records(clips, timeline_frame_rate=timeline_rate)
                        self.assertEqual(first, second)

    def test_record_frames_are_counted_at_the_timeline_rate(self):
        clips = [self._clip("a", "24", "01:00:05:00"), self._clip("b", "60", "01:00:10:30")]
        self.assertEqual(self._records(clips, timeline_frame_rate="24"), [120, 252])
        self.assertEqual(self._records(clips, timeline_frame_rate="25"), [125, 262])

    def test_mixed_rates_without_a_timeline_rate_are_refused(self):
        clips = [self._clip("a", "24", "01:00:05:00"), self._clip("b", "60", "01:00:10:00")]
        plan, err = build_multicam_setup_plan(
            FolderStub(clips), {"clip_ids": ["a", "b"], "sync_mode": "source_timecode"}, find_clip
        )
        self.assertIsNone(plan)
        self.assertIn("frame rate", err["error"])

    def test_a_trimmed_head_moves_the_angle_by_the_same_amount(self):
        clips = [self._clip("a", "24", "01:00:05:00"), self._clip("b", "60", "01:00:05:00")]
        plan, err = build_multicam_setup_plan(
            FolderStub(clips),
            {
                "angles": [{"clip_id": "a", "start_frame": 24}, {"clip_id": "b", "start_frame": 60}],
                "sync_mode": "source_timecode",
                "timeline_frame_rate": "24",
            },
            find_clip,
        )
        self.assertIsNone(err)
        self.assertEqual([row["record_frame"] for row in plan["append_rows"]], [144, 144])

    def test_offset_in_seconds_is_placed_at_the_timeline_rate(self):
        clips = [self._clip("a", "24", ""), self._clip("b", "60", "")]
        params = {
            "angles": [{"clip_id": "a"}, {"clip_id": "b", "record_offset_seconds": -2.0}],
            "sync_mode": "record_frame",
            "record_frame_start": 240,
        }
        plan, err = build_multicam_setup_plan(
            FolderStub(clips), {**params, "timeline_frame_rate": "24"}, find_clip
        )
        self.assertIsNone(err)
        self.assertEqual([row["record_frame"] for row in plan["append_rows"]], [240, 192])
        params["angles"][1]["record_offset_seconds"] = "soon"
        _, err = build_multicam_setup_plan(
            FolderStub(clips), {**params, "timeline_frame_rate": "24"}, find_clip
        )
        self.assertIn("record_offset_seconds", err["error"])

    def test_both_servers_place_angles_at_the_project_rate(self):
        from unittest import mock

        from src.granular import media_pool as granular

        clips = [self._clip("a", "24", "01:00:05:00"), self._clip("b", "60", "01:00:10:00")]
        project = ProjectStub()
        project.GetSetting = lambda key="": "25" if key == "timelineFrameRate" else ""
        pool = MediaPoolStub(FolderStub(clips))
        params = {"clip_ids": ["a", "b"], "sync_mode": "source_timecode", "dry_run": True}
        compound = _setup_multicam_timeline(project, pool, params)
        with mock.patch.object(granular, "_get_mp", return_value=(project, pool, None)):
            full = granular.setup_multicam_timeline(**params)
        for result in (compound, full):
            self.assertEqual([row["record_frame"] for row in result["append_rows"]], [125, 250])

    def test_a_frame_number_is_never_the_first_digits_of_something_else(self):
        for key in ("start_frame", "end_frame", "record_frame", "record_offset"):
            for value in ("00:00:10:00", "12 to 40"):
                with self.subTest(key=key, value=value):
                    plan, err = build_multicam_setup_plan(
                        self.root,
                        {"angles": [{"clip_id": "a", key: value}], "sync_mode": "record_frame"},
                        find_clip,
                    )
                    self.assertIsNone(plan)
                    self.assertIn(key, err["error"])
        plan, err = build_multicam_setup_plan(
            self.root,
            {"angles": [{"clip_id": "a", "record_frame": "1,000", "end_frame": "40 frames"}], "sync_mode": "record_frame"},
            find_clip,
        )
        self.assertIsNone(err)
        self.assertEqual((plan["angles"][0]["record_frame"], plan["angles"][0]["source_end"]), (1000, 40))

    def test_a_duration_given_as_timecode_is_counted_not_truncated(self):
        clip = MediaPoolItemStub("a", "a.mov", {"FPS": "24", "Duration": "00:00:10:00"})
        clip.GetDuration = lambda: "01:00:00:00"
        plan, err = build_multicam_setup_plan(FolderStub([clip]), {"clip_ids": ["a"]}, find_clip)
        self.assertIsNone(err)
        self.assertEqual(plan["angles"][0]["source_end"], 86400)

    def test_setup_multicam_timeline_creates_tracks_and_appends_audio_when_requested(self):
        project = ProjectStub()
        pool = MediaPoolStub(self.root)

        result = _setup_multicam_timeline(
            project,
            pool,
            {"name": "MC Prep", "clip_ids": ["a", "b"], "include_audio": True, "start_timecode": "01:00:00:00"},
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["timeline_name"], "MC Prep")
        self.assertIs(project.current_timeline, pool.timeline)
        self.assertEqual(pool.timeline.track_counts["video"], 2)
        self.assertEqual(pool.timeline.track_counts["audio"], 2)
        self.assertEqual(len(pool.appended), 4)
        self.assertEqual([row["mediaType"] for row in pool.appended], [1, 2, 1, 2])
        self.assertEqual([row["trackIndex"] for row in pool.appended], [1, 1, 2, 2])
        self.assertEqual(pool.appended[0]["recordFrame"], 108000)

    def test_a_dropped_angle_is_reported_and_not_blamed_on_another(self):
        for answer in (lambda out: out[:1], lambda out: out + out[:1]):
            pool = MediaPoolStub(self.root)
            place = pool.AppendToTimeline
            pool.AppendToTimeline = lambda infos: answer(place(infos))
            result = _setup_multicam_timeline(ProjectStub(), pool, {"name": "MC", "clip_ids": ["a", "b"]})
            self.assertTrue(all("setup_row" not in item for item in result["items"]))
            self.assertEqual(result["success"], len(result["items"]) >= 2)


if __name__ == "__main__":
    unittest.main()
