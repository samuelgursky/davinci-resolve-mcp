"""timeline.rebuild_offline: new timelines for clips a Start TC change took offline (#447).

The stand-in follows what was measured on Studio 19.1.3.7: an offline item has no pool clip
and no source frames, but still answers its offset, its source times, its look and its links.
"""

import copy
import unittest
from unittest import mock

from src import server
from src.utils import destructive_hook, offline_rebuild
from src.utils.execution_lifecycle import classify_operation_risk
from tests.replace_item_fakes import Item, Media, Pool, Project, Timeline, World

HOUR = 3600.0


class Clip(Media):
    def __init__(self, world, uid, name, fps="24", frames="500"):
        super().__init__(world, uid, fps)
        self.name, self.frames = name, frames

    def GetName(self):
        return self.name

    def GetClipProperty(self, key=None):
        return {"FPS": self.fps, "Frames": self.frames}.get(key)


class Cut(Item):
    """An item with a source time, whose clip can go offline."""

    offline = False
    title = False
    speed = 1.0

    def GetName(self):
        return self.media.name

    def GetMediaPoolItem(self):
        return None if self.offline or self.title else self.media

    def GetLeftOffset(self):
        return None if self.title else round(self.source * 24 / float(self.media.fps) - 0.01)

    def GetSourceStartTime(self):
        return None if self.title else HOUR + self.source / float(self.media.fps)

    def GetSourceEndTime(self):
        return None if self.title else HOUR + self.source / float(self.media.fps) + self.speed * self.duration / 24


class Edit(Timeline):
    def __init__(self, project, name, uid, world):
        super().__init__(world, video=1, audio=1)
        self.project, self.name, self.uid, self.locked = project, name, uid, set()

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def SetName(self, name):
        self.name = name
        return True

    def GetIsTrackLocked(self, kind, index):
        return self.project.GetCurrentTimeline() is self and (kind, index) in self.locked

    def SetTrackLock(self, kind, index, locked):
        (self.locked.add if locked else self.locked.discard)((kind, index))
        return True

    def DeleteClips(self, items, ripple=False):
        if any(item.track in self.locked for item in items):
            return False
        return super().DeleteClips(items, ripple)

    def DuplicateTimeline(self, name):
        made = Edit(self.project, name, f"tl-{len(self.project.every) + 1}", self.world)
        made.locked = set(self.locked)
        twins = {}
        for track, items in self.tracks.items():
            for item in items:
                twin = copy.copy(item)
                twin.uid = f"{item.uid}-copy{len(self.project.every)}"
                if item.offline:
                    twin.comps = []  # measured: a duplicate drops the comps of offline items
                twins[item.uid] = twin
                made.tracks[track].append(twin)
        for twin in twins.values():
            twin.links = [twins[other.uid] for other in twin.links]
        self.project.every.append(made)
        self.project.timeline = made
        return made


class Bin(Pool):
    """The media pool, appending to whichever timeline is current."""

    def __init__(self, world, project):
        super().__init__(world, None)
        self.project = project

    def AppendToTimeline(self, infos):
        self.timeline = self.project.timeline
        with mock.patch("tests.replace_item_fakes.Item", Cut):
            made = super().AppendToTimeline(infos)
        for item, info in zip(made, infos):
            frames = info["endFrame"] - info["startFrame"]
            item.duration = round(frames * 24 / float(info["mediaPoolItem"].fps))
        return made


class Show(Project):
    def __init__(self, world):
        super().__init__(world, None, None)
        self.pool, self.every = Bin(world, self), []

    def GetTimelineCount(self):
        return len(self.every)

    def GetTimelineByIndex(self, index):
        return self.every[index - 1]

    def SetCurrentTimeline(self, timeline):
        self.timeline = timeline
        return True


class RebuildOffline(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.show = Show(self.world)
        self.a, self.b = Clip(self.world, "id-a", "A.mov"), Clip(self.world, "id-b", "B.mov")
        self.show.pool.clips = [self.a, self.b]
        self.cut = self.timeline("Cut")
        self.show.timeline = self.cut
        self.kept = self.place(self.cut, self.b, 0, 24)
        self.off = self.place(self.cut, self.a, 24, 48, source=48, offline=True)
        self.off.comps, self.off.grade, self.off.nodes = ["comp"], "look", 3
        self.off.props["ZoomX"], self.off.color = 1.5, "Orange"
        self.off.markers = {5: {"color": "Red", "name": "m", "note": "n", "duration": 1, "customData": ""}}
        self.sound = self.place(self.cut, self.a, 24, 48, source=48, offline=True, kind="audio")
        self.off.links, self.sound.links = [self.sound], [self.off]

    def timeline(self, name):
        made = Edit(self.show, name, f"tl-{len(self.show.every) + 1}", self.world)
        self.show.every.append(made)
        return made

    def place(self, timeline, clip, start, duration, *, source=0, offline=False, kind="video", **traits):
        item = Cut(self.world, clip, start, duration, source, uid=f"i-{next(self.world.ids)}", track=(kind, 1))
        item.offline = offline
        for key, value in traits.items():
            setattr(item, key, value)
        timeline.tracks[(kind, 1)].append(item)
        return item

    def run_it(self, **params):
        with mock.patch.object(server, "_playback_refusal", return_value=None), \
                mock.patch.object(server, "get_resolve", return_value=None):
            return server._timeline_rebuild_offline_impl(self.show, self.cut, params)

    def named(self, name):
        return next((t for t in self.show.every if t.name == name), None)

    def assert_original_untouched(self):
        self.assertEqual(self.cut.tracks[("video", 1)][:2], [self.kept, self.off])
        self.assertEqual(self.cut.deleted, [])
        self.assertIs(self.show.timeline, self.cut)

    def test_offline_clips_come_back_with_what_they_carried(self):
        out = self.run_it()
        self.assertTrue(out["success"], out)
        row = out["timelines"][0]
        self.assertEqual((row["status"], row["timeline_name"], row["still_offline"]), ("rebuilt", "Cut (rebuilt)", 0))
        made = self.named("Cut (rebuilt)")
        kept, back = made.GetItemListInTrack("video", 1)
        self.assertEqual((back.GetMediaPoolItem(), back.start, back.duration, back.source), (self.a, 24, 48, 48))
        self.assertEqual((back.grade, back.props["ZoomX"], back.color, list(back.markers), len(back.comps)),
                         ("look", 1.5, "Orange", [5], 1))
        self.assertEqual([i.track for i in back.links], [("audio", 1)])
        self.assertTrue(kept.uid.startswith(self.kept.uid), "a clip that was online was replaced")
        self.assert_original_untouched()

    def test_dry_run_changes_nothing(self):
        out = self.run_it(dry_run=True)
        self.assertEqual(out["counts"], {"would_rebuild": 1})
        self.assertEqual([r["source_start"] for r in out["timelines"][0]["replace"]], [48, 48])
        self.assertEqual(len(self.show.every), 1)

    def test_sent_again_it_makes_no_second_copy(self):
        self.run_it()
        self.assertEqual(self.run_it()["counts"], {"exists": 1})
        self.assertEqual(len(self.show.every), 2)

    def test_locked_track_is_opened_for_the_copy_and_locked_again(self):
        self.cut.locked = {("video", 1)}
        self.assertTrue(self.run_it()["success"])
        self.assertEqual(self.named("Cut (rebuilt)").locked, {("video", 1)})
        self.assertEqual(self.cut.locked, {("video", 1)})

    def test_speed_change_blocks_the_timeline_unless_partial(self):
        self.place(self.cut, self.a, 72, 48, source=100, offline=True, speed=2.0)
        out = self.run_it()
        row = out["timelines"][0]
        self.assertFalse(out["success"])
        self.assertEqual((row["status"], row["could_replace"]), ("blocked", 2))
        self.assertIn("speed change", row["blocked"][0]["reason"])
        self.assertEqual(len(self.show.every), 1)
        row = self.run_it(allow_partial=True)["timelines"][0]
        self.assertEqual((row["status"], row["still_offline"]), ("partly_rebuilt", 1))
        self.assertTrue(self.named("Cut (rebuilt)").GetItemListInTrack("video", 1)[2].offline)

    def test_a_shared_name_is_not_guessed(self):
        self.show.pool.clips.append(Clip(self.world, "id-a2", "A.mov"))
        row = self.run_it()["timelines"][0]
        self.assertEqual(row["status"], "blocked")
        self.assertIn("id-a2", row["blocked"][0]["reason"])
        self.assertTrue(self.run_it(clip_map={"A.mov": "id-a"})["success"])

    def test_a_missing_name_and_a_wrong_id_are_reported(self):
        self.show.pool.clips = [self.b]
        self.assertIn("no clip in the Media Pool", self.run_it()["timelines"][0]["blocked"][0]["reason"])
        self.assertIn("no clip id", self.run_it(clip_map={"A.mov": "x"})["timelines"][0]["blocked"][0]["reason"])

    def test_a_clip_too_short_for_the_range_is_refused(self):
        self.a.frames = "60"
        self.assertIn("another clip", self.run_it()["timelines"][0]["blocked"][0]["reason"])

    def test_titles_are_left_alone(self):
        self.place(self.cut, Clip(self.world, "t", "Text"), 200, 24, title=True)
        row = self.run_it()["timelines"][0]
        self.assertEqual((row["status"], row["titles_and_generators"]), ("rebuilt", 1))

    def test_another_frame_rate_is_flagged_and_old_start_tc_makes_it_exact(self):
        slow = Clip(self.world, "id-c", "C.mov", fps="25")
        self.show.pool.clips.append(slow)
        self.place(self.cut, slow, 72, 48, source=52, offline=True)
        row = next(r for r in self.run_it(dry_run=True)["timelines"][0]["replace"] if r["name"] == "C.mov")
        self.assertIn("one source frame out", row["note"])
        exact = self.run_it(dry_run=True, old_start_tc={"C.mov": "01:00:00:00"})["timelines"][0]["replace"]
        row = next(r for r in exact if r["name"] == "C.mov")
        self.assertEqual((row["source_start"], "note" in row), (52, False))
        wrong = self.run_it(dry_run=True, old_start_tc={"C.mov": "02:00:00:00"})["timelines"][0]
        self.assertIn("does not agree", wrong["blocked"][0]["reason"])

    def test_an_append_that_fails_leaves_an_unfinished_name_and_the_original(self):
        self.world.faults["append"] = 1
        out = self.run_it()
        row = out["timelines"][0]
        self.assertFalse(out["success"])
        self.assertEqual((row["status"], row["still_offline"]), ("incomplete", 1))
        self.assertIsNone(self.named("Cut (rebuilt)"))
        self.assertIsNotNone(self.named("Cut (rebuild unfinished)"))
        self.assert_original_untouched()

    def test_a_grade_that_did_not_copy_is_not_called_rebuilt(self):
        self.world.faults["CopyGrades"] = True
        row = self.run_it()["timelines"][0]
        self.assertEqual(row["status"], "incomplete")
        self.assertEqual([c["check"] for c in row["replaced"][0]["failed_checks"]], ["grades"])

    def test_all_leaves_out_copies_and_archives(self):
        other = self.timeline("Other")
        self.place(other, self.a, 0, 24, source=10, offline=True)
        for name in ("Cut_archived_v01", "Cut (rebuild unfinished)"):
            self.place(self.timeline(name), self.a, 0, 24, offline=True)
        self.timeline("Clean")
        out = self.run_it(timelines="all")
        self.assertEqual(out["counts"], {"rebuilt": 2, "nothing_offline": 1})
        self.assertEqual([r["timeline"] for r in out["left_out"]], ["Cut_archived_v01", "Cut (rebuild unfinished)"])
        self.assertIs(self.show.timeline, self.cut)

    def test_timelines_that_share_a_name_are_refused_not_called_done(self):
        self.place(self.timeline("Cut"), self.a, 0, 24, source=10, offline=True)
        out = self.run_it(timelines="all")
        self.assertEqual(out["counts"], {"blocked": 2})
        self.assertIn("Several timelines", out["timelines"][0]["error"])
        self.assertEqual(len(self.show.every), 2)

    def test_named_timelines_and_bad_parameters(self):
        self.timeline("Clean")
        self.assertEqual(self.run_it(timelines=["Clean"])["counts"], {"nothing_offline": 1})
        for params in ({"timelines": ["Nope"]}, {"timelines": []}, {"clip_map": ["x"]}, {"old_start_tc": "x"}):
            self.assertIn("error", self.run_it(**params), params)
        self.assertEqual(len(self.show.every), 2)

    def test_an_unreadable_track_is_a_failure_not_an_empty_one(self):
        with mock.patch.object(Edit, "GetItemListInTrack", return_value=None):
            self.assertEqual(self.run_it()["counts"], {"failed": 1})


class Registration(unittest.TestCase):
    def test_gated_as_a_write_that_keeps_the_original(self):
        self.assertTrue(destructive_hook.is_destructive("timeline", "rebuild_offline"))
        self.assertIn(("timeline", "rebuild_offline"), destructive_hook.NON_MUTATING_TIMELINE_ACTIONS)
        self.assertIn(("timeline", "rebuild_offline"), destructive_hook.NATIVE_DRY_RUN_ACTIONS)
        self.assertTrue(classify_operation_risk("timeline", "rebuild_offline", {}).to_dict()["recognised"])

    def test_normal_speed_at_2997_is_not_a_speed_change(self):
        for rate in (30, 30000 / 1001):
            item = mock.Mock(GetSourceStartTime=lambda: 0.0, GetSourceEndTime=lambda rate=rate: 9000 / rate)
            self.assertFalse(offline_rebuild._retimed(item, 9000, 29.97))


if __name__ == "__main__":
    unittest.main()
