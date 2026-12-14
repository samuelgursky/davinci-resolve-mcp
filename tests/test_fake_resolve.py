"""The shared fake Resolve: it offers only real methods, and answers the way Resolve was measured to."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from src.utils.resolve_probe import api_constant, has_method
from tests import fake_resolve
from tests.fake_resolve import FakeResolve

BLUE = ("Blue", "note", "", 1, "")


def handles(resolve):
    """One handle of every kind, by the class name the API listing uses."""
    project = resolve.project
    clip = project.root.add_clip("shot.mov", frames=100)
    item = resolve.timeline.add_item("shot.mov", 86400, 48, clip=clip)
    album = project.gallery.albums[0]
    return {
        "Resolve": resolve, "ProjectManager": resolve.manager, "Project": project,
        "MediaPool": project.pool, "Folder": project.root, "MediaPoolItem": clip,
        "Timeline": resolve.timeline, "TimelineItem": item, "Graph": item.GetNodeGraph(),
        "Gallery": project.gallery, "GalleryStillAlbum": album, "GalleryStill": resolve.timeline.GrabStill(),
    }


class OnlyRealMethodsTest(unittest.TestCase):
    def test_every_method_the_fake_offers_is_in_the_api_listing(self):
        listing = fake_resolve.api_listing()
        fakes = fake_resolve.handle_classes()
        self.assertEqual(sorted(cls.api for cls in fakes), sorted(handles(FakeResolve())))
        for cls in fakes:
            with self.subTest(cls=cls.api):
                offered = {name for name in dir(cls) if name[:1].isupper()}
                self.assertEqual(offered - listing[cls.api], set())

    def test_the_guard_sees_a_method_that_resolve_does_not_have(self):
        self.assertNotIn("Razor", fake_resolve.api_listing()["Timeline"])
        self.assertIn("DeleteClips", fake_resolve.api_listing()["Timeline"])

    def test_a_misspelt_call_name_is_refused_by_every_switch(self):
        resolve = FakeResolve()
        for switch in (resolve.park, resolve.accept_only, resolve.without, lambda key: resolve.answer(key, None),
                       lambda key: resolve.swap_between(key, "Timeline.GetName"),
                       lambda key: resolve.swap_between("Timeline.GetName", key)):
            with self.assertRaises(ValueError):
                switch("Timeline.Razor")


class AttributeTest(unittest.TestCase):
    def test_unknown_attributes_look_present_but_are_none(self):
        for kind, handle in handles(FakeResolve()).items():
            with self.subTest(kind=kind):
                self.assertTrue(hasattr(handle, "TotallyMadeUpName"))
                self.assertIsNone(handle.TotallyMadeUpName)
                self.assertFalse(has_method(handle, "TotallyMadeUpName"))
                self.assertNotIn("TotallyMadeUpName", dir(handle))

    def test_dir_lists_the_methods_and_nothing_else(self):
        for kind, handle in handles(FakeResolve()).items():
            with self.subTest(kind=kind):
                self.assertLessEqual(set(dir(handle)), fake_resolve.api_listing()[kind])
                self.assertTrue(all(has_method(handle, name) for name in dir(handle)))

    def test_a_build_without_a_method(self):
        resolve = FakeResolve()
        resolve.without("Timeline.DeleteClips")
        self.assertFalse(has_method(resolve.timeline, "DeleteClips"))
        self.assertNotIn("DeleteClips", dir(resolve.timeline))
        self.assertTrue(has_method(resolve.timeline, "GetName"))

    def test_a_planned_answer_adds_a_real_method_the_fake_does_not_model(self):
        resolve = FakeResolve()
        self.assertFalse(has_method(resolve.timeline, "DetectSceneCuts"))
        resolve.answer("Timeline.DetectSceneCuts", True)
        self.assertIn("DetectSceneCuts", dir(resolve.timeline))
        self.assertIs(resolve.timeline.DetectSceneCuts(), True)

    def test_keyword_arguments_are_not_accepted(self):
        with self.assertRaises(TypeError):
            FakeResolve().timeline.GetTrackCount(trackType="video")


class ConstantsTest(unittest.TestCase):
    def test_constants_are_none_until_a_pool_or_a_timeline_was_fetched(self):
        resolve = FakeResolve()
        self.assertIsNotNone(resolve.KEYFRAME_MODE_ALL)
        self.assertIsNone(resolve.AUDIO_SYNC_MODE)
        self.assertIsNone(resolve.EXPORT_EDL)
        project = resolve.GetProjectManager().GetCurrentProject()
        self.assertIsNone(resolve.AUDIO_SYNC_MODE)
        project.GetMediaPool()
        self.assertIsNotNone(resolve.AUDIO_SYNC_MODE)
        self.assertIsNone(resolve.EXPORT_EDL)
        project.GetCurrentTimeline()
        self.assertIsNotNone(resolve.EXPORT_EDL)
        self.assertNotEqual(resolve.EXPORT_EDL, resolve.EXPORT_OTIO)
        self.assertEqual(api_constant(resolve, "EXPORT_CMX_3600", "fallback"), "fallback")


class SwitchesTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve()
        self.timeline = self.resolve.timeline

    def test_calls_are_counted_and_logged_by_name(self):
        self.timeline.AddMarker(5, *BLUE)
        self.timeline.GetMarkers()
        self.timeline.GetMarkers()
        self.assertEqual(self.resolve.calls, {"Timeline.AddMarker": 1, "Timeline.GetMarkers": 2})
        self.assertEqual(self.resolve.log[0], ("Timeline.AddMarker", (5, *BLUE)))

    def test_a_parked_call_waits_until_it_is_released(self):
        answers = []
        caller = threading.Thread(target=lambda: answers.append(self.timeline.SetName("Renamed")), daemon=True)
        with self.resolve.park("Timeline.SetName") as parked:
            caller.start()
            parked.wait_until_called()
            self.assertEqual((answers, self.timeline.name), ([], "Cut"))
            self.assertEqual(self.timeline.GetName(), "Cut", "other calls keep working")
        caller.join(30)
        self.assertEqual((answers, self.timeline.name), ([True], "Renamed"))
        self.assertTrue(self.timeline.SetName("Again"), "a released call no longer parks")

    def test_planned_answers_do_no_work_and_run_out(self):
        for value in (None, False, ""):
            self.resolve.answer("Timeline.SetName", value, times=1)
        self.assertEqual([self.timeline.SetName("x") for _ in range(3)], [None, False, ""])
        self.assertEqual(self.timeline.name, "Cut")
        self.assertTrue(self.timeline.SetName("x"))
        self.assertEqual(self.timeline.name, "x")

    def test_a_lasting_answer_is_replaced_and_taken_back(self):
        self.resolve.answer("Timeline.SetName", False)
        self.resolve.answer("Timeline.SetName", None)
        self.assertIsNone(self.timeline.SetName("x"))
        self.resolve.normal("Timeline.SetName")
        self.assertTrue(self.timeline.SetName("x"))

    def test_an_answer_can_be_for_one_handle_only(self):
        other = self.resolve.project.add_timeline("Other")
        self.resolve.answer("Timeline.GetUniqueId", None, on=other)
        self.assertIsNone(other.GetUniqueId())
        self.assertEqual(self.timeline.GetUniqueId(), self.timeline.uid)

    def test_an_exception_is_raised(self):
        self.resolve.answer("Timeline.GetName", RuntimeError("bridge went away"))
        with self.assertRaisesRegex(RuntimeError, "went away"):
            self.timeline.GetName()

    def test_accepted_writes_that_change_nothing(self):
        self.resolve.accept_only("Timeline.AddMarker")
        self.assertIs(self.timeline.AddMarker(5, *BLUE), True)
        self.assertEqual(self.timeline.GetMarkers(), {})

    def test_the_timeline_is_swapped_between_two_calls(self):
        other = self.resolve.project.add_timeline("Other")
        project = self.resolve.project
        self.resolve.swap_between("Timeline.GetName", "Project.GetCurrentTimeline", timeline=other)
        self.assertIs(project.GetCurrentTimeline(), self.timeline, "nothing happens before the first call")
        self.timeline.GetName()
        self.assertIs(self.resolve.timeline, self.timeline, "nor before the second")
        self.assertIs(project.GetCurrentTimeline(), other)
        project.SetCurrentTimeline(self.timeline)
        self.assertIs(project.GetCurrentTimeline(), self.timeline, "it happens once")

    def test_the_project_is_swapped_between_two_calls_of_the_same_name(self):
        other = self.resolve.add_project("Other Show")
        manager = self.resolve.manager
        self.resolve.swap_between(*["ProjectManager.GetCurrentProject"] * 2, project=other)
        self.assertEqual(manager.GetCurrentProject().GetName(), "Show")
        self.assertEqual(manager.GetCurrentProject().GetName(), "Other Show")


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve()
        self.manager = self.resolve.manager

    def test_unsaved_work_is_lost_on_a_switch_and_saved_work_is_not(self):
        self.resolve.add_project("Other Show")
        self.resolve.project.SetSetting("timelineFrameRate", "25")
        self.assertEqual(self.manager.LoadProject("Other Show").GetName(), "Other Show")
        self.assertEqual(self.resolve.lost, ["Show"])
        self.resolve.project.SetSetting("timelineFrameRate", "25")
        self.assertTrue(self.manager.SaveProject())
        self.assertIsNotNone(self.manager.LoadProject("Show"))
        self.assertEqual(self.resolve.lost, ["Show"])

    def test_a_created_project_that_was_never_saved_is_gone(self):
        self.manager.CreateProject("Scratch")
        self.manager.LoadProject("Show")
        self.assertIsNone(self.manager.LoadProject("Scratch"))
        self.manager.CreateProject("Scratch")
        self.manager.SaveProject()
        self.manager.LoadProject("Show")
        self.assertEqual(self.manager.LoadProject("Scratch").GetName(), "Scratch")

    def test_closing_opens_an_untitled_project_that_cannot_be_saved(self):
        self.assertFalse(self.manager.DeleteProject("Show"), "the open project is locked")
        self.assertTrue(self.manager.CloseProject(self.resolve.project))
        self.assertEqual(self.resolve.project.GetName(), "Untitled Project")
        self.assertFalse(self.manager.SaveProject())
        self.assertTrue(self.manager.DeleteProject("Show"))
        self.assertIsNone(self.manager.LoadProject("Show"))

    def test_closing_while_rendering_wedges_every_later_render(self):
        project = self.resolve.project
        project.SetRenderSettings({"TargetDir": "out"})
        self.assertTrue(project.StartRendering(project.AddRenderJob()))
        self.manager.CloseProject(project)
        self.assertTrue(self.resolve.project.IsRenderingInProgress())
        self.resolve.project.StopRendering()
        self.assertTrue(self.resolve.project.IsRenderingInProgress())
        self.assertFalse(self.resolve.Quit())


class MediaPoolTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve()
        self.project = self.resolve.project
        self.pool = self.project.pool
        self.clip = self.project.root.add_clip("shot.mov", frames=100, audio=True)

    def test_an_append_places_video_and_linked_audio_at_the_end(self):
        for start in (86400, 86500):
            video, audio = self.pool.AppendToTimeline([self.clip])
            self.assertEqual((video.GetStart(), video.GetEnd()), (start, start + 100))
            self.assertEqual(video.GetLinkedItems(), [audio])
            self.assertEqual(audio.GetTrackTypeAndIndex(), ["audio", 1])
        self.assertEqual(self.resolve.timeline.GetEndFrame(), 86600)

    def test_the_end_frame_is_exclusive_and_the_record_frame_absolute(self):
        item, = self.pool.AppendToTimeline([{"mediaPoolItem": self.clip, "startFrame": 10, "endFrame": 30,
                                             "recordFrame": 86450, "mediaType": 1}])
        self.assertEqual((item.GetStart(), item.GetDuration(), item.GetLeftOffset()), (86450, 20, 10))

    def test_an_overlapping_append_returns_an_item_without_an_id_and_places_nothing(self):
        row = {"mediaPoolItem": self.clip, "recordFrame": 86400, "mediaType": 1}
        self.pool.AppendToTimeline([row])
        ghost, = self.pool.AppendToTimeline([row])
        self.assertFalse(ghost.GetUniqueId())
        self.assertEqual(len(self.resolve.timeline.GetItemListInTrack("video", 1)), 1)

    def test_clips_move_between_folders_and_timelines_are_clips_too(self):
        folder = self.pool.AddSubFolder(self.project.root, "Day 1")
        self.assertTrue(self.pool.MoveClips([self.clip], folder))
        self.assertEqual(folder.GetClipList(), [self.clip])
        self.assertEqual([c.GetClipProperty("Type") for c in self.project.root.GetClipList()], ["Timeline"])
        self.assertIsNone(self.pool.CreateTimelineFromClips("Assembly", [self.clip]),
                          "the clips must be in the current folder")
        self.assertTrue(self.pool.SetCurrentFolder(folder))
        self.assertEqual(self.pool.CreateTimelineFromClips("Assembly", [self.clip]).GetName(), "Assembly")
        self.assertEqual(self.resolve.timeline.name, "Assembly")

    def test_import_takes_the_files_that_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "new.mov")
            with open(path, "wb"):
                pass
            items = self.pool.ImportMedia([path, os.path.join(tmp, "missing.mov")])
        self.assertEqual([item.GetClipProperty("File Path") for item in items], [path])


class TimelineTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve()
        self.timeline = self.resolve.timeline
        self.a = self.timeline.add_item("A", 86400, 48)
        self.b = self.timeline.add_item("B", 86448, 48)

    def test_delete_clips_needs_the_edit_page_and_an_unlocked_track(self):
        self.resolve.page = "fairlight"
        self.assertIs(self.timeline.DeleteClips([self.a], False), False)
        self.resolve.page = "edit"
        self.timeline.SetTrackLock("video", 1, True)
        self.assertIs(self.timeline.DeleteClips([self.a], False), False)
        self.timeline.SetTrackLock("video", 1, False)
        self.assertIs(self.timeline.DeleteClips([self.a], False), True)
        self.assertEqual([i.GetStart() for i in self.timeline.GetItemListInTrack("video", 1)], [86448])

    def test_a_ripple_delete_closes_the_gap(self):
        self.timeline.DeleteClips([self.a], True)
        self.assertEqual(self.b.GetStart(), 86400)

    def test_marks_are_stored_as_given_and_render_marks_are_clamped(self):
        self.assertEqual(self.timeline.GetMarkInOut(), {})
        self.timeline.SetMarkInOut(10, 20)
        marks = self.timeline.GetMarkInOut()["video"]
        self.assertEqual(marks, {"in": 10, "out": 20})
        project = self.resolve.project
        self.assertTrue(project.SetRenderSettings({"TargetDir": "out", "MarkIn": marks["in"], "MarkOut": marks["out"]}))
        project.AddRenderJob()
        job, = project.GetRenderJobList()
        self.assertEqual((job["MarkIn"], job["MarkOut"]), (86400, 86400))

    def test_a_duplicate_becomes_current_and_shares_no_items(self):
        copy = self.timeline.DuplicateTimeline("Copy")
        self.assertIs(self.resolve.timeline, copy)
        copied = copy.GetItemListInTrack("video", 1)
        self.assertEqual([i.GetName() for i in copied], ["A", "B"])
        self.assertTrue({i.GetUniqueId() for i in copied}.isdisjoint({self.a.uid, self.b.uid}))
        copied[0].AddMarker(0, *BLUE)
        copy.DeleteClips([copied[1]], False)
        self.assertEqual(self.a.GetMarkers(), {})
        self.assertEqual(len(self.timeline.GetItemListInTrack("video", 1)), 2)

    def test_markers_are_kept_by_frame(self):
        self.assertTrue(self.a.AddMarker(3, "Blue", "n", "note", 2, "id-1"))
        self.assertFalse(self.a.AddMarker(3, *BLUE), "one marker per frame")
        self.assertEqual(self.a.GetMarkers()[3]["customData"], "id-1")
        self.assertTrue(self.a.DeleteMarkerByCustomData("id-1"))
        self.assertFalse(self.a.DeleteMarkerAtFrame(3))

    def test_the_item_under_the_playhead(self):
        self.assertEqual(self.timeline.GetCurrentTimecode(), "01:00:00:00")
        self.assertTrue(self.timeline.SetCurrentTimecode("01:00:02:00"))
        self.assertIs(self.timeline.GetCurrentVideoItem(), self.b)

    def test_an_export_needs_the_constant_not_its_name(self):
        self.resolve.manager.GetCurrentProject().GetCurrentTimeline()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cut.edl")
            self.assertFalse(self.timeline.Export(path, "EXPORT_EDL", "EXPORT_NONE"))
            self.assertFalse(os.path.exists(path))
            self.assertTrue(self.timeline.Export(path, self.resolve.EXPORT_EDL, self.resolve.EXPORT_NONE))
            self.assertTrue(os.path.isfile(path))


class GradeTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve(page="color")
        self.a = self.resolve.timeline.add_item("A", 86400, 48)
        self.b = self.resolve.timeline.add_item("B", 86448, 48)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.drx = os.path.join(folder.name, "warm.drx")
        with open(self.drx, "w", encoding="utf-8") as handle:
            handle.write("<still/>")

    def test_grade_writes_answer_false_off_the_color_page_and_reads_still_work(self):
        self.resolve.page = "edit"
        graph = self.a.GetNodeGraph()
        self.assertIs(self.a.AddVersion("v2", 0), False)
        self.assertIs(graph.ApplyGradeFromDRX(self.drx, 0), False)
        self.assertEqual((self.a.GetVersionNameList(0), graph.GetNumNodes()), (["Version 1"], 1))
        self.assertTrue(self.resolve.OpenPage("color"))
        self.assertIs(self.a.AddVersion("v2", 0), True)
        self.assertIs(graph.ApplyGradeFromDRX(self.drx, 0), True)

    def test_a_new_version_is_current_and_an_old_graph_handle_follows_it(self):
        graph = self.a.GetNodeGraph()
        self.a.AddVersion("backup", 0)
        self.assertEqual(self.a.GetCurrentVersion(), {"versionName": "backup", "versionType": 0})
        graph.ApplyGradeFromDRX(self.drx, 0)
        self.assertEqual(graph.GetToolsInNode(1), ["warm"])
        self.a.LoadVersionByName("Version 1", 0)
        self.assertFalse(graph.GetToolsInNode(1))

    def test_copied_grades_are_copies(self):
        self.a.GetNodeGraph().ApplyGradeFromDRX(self.drx, 0)
        self.assertTrue(self.a.CopyGrades([self.b]))
        self.assertEqual(self.b.GetNodeGraph().GetToolsInNode(1), ["warm"])
        self.a.GetNodeGraph().ResetAllGrades()
        self.assertEqual(self.b.GetNodeGraph().GetToolsInNode(1), ["warm"])

    def test_a_still_lands_in_the_current_album(self):
        gallery = self.resolve.project.GetGallery()
        album = gallery.CreateGalleryStillAlbum()
        self.assertTrue(gallery.SetCurrentStillAlbum(album))
        still = self.resolve.timeline.GrabStill()
        self.assertEqual(album.GetStills(), [still])
        self.assertTrue(album.SetLabel(still, "hero"))
        self.assertEqual(album.GetLabel(still), "hero")
        self.assertTrue(album.DeleteStills([still]))
        self.assertEqual(album.GetStills(), [])


class RenderQueueTest(unittest.TestCase):
    def setUp(self):
        self.resolve = FakeResolve()
        self.project = self.resolve.project

    def test_a_job_runs_and_finishes(self):
        self.assertEqual(self.project.AddRenderJob(), "", "no target folder was ever set")
        self.project.SetRenderSettings({"TargetDir": "out", "CustomName": "master"})
        first, second = self.project.AddRenderJob(), self.project.AddRenderJob()
        self.assertNotEqual(first, second)
        self.assertEqual(self.project.GetRenderJobList()[0]["OutputFilename"], "master.mp4")
        self.assertFalse(self.project.StartRendering("no such job"))
        self.assertTrue(self.project.StartRendering([first], False))
        self.assertTrue(self.project.IsRenderingInProgress())
        self.assertEqual(self.project.GetRenderJobStatus(first)["JobStatus"], "Rendering")
        self.assertEqual(self.project.GetRenderJobStatus(second)["JobStatus"], "Ready")
        self.project.finish_render()
        self.assertFalse(self.project.IsRenderingInProgress())
        self.assertEqual(self.project.GetRenderJobStatus(first)["CompletionPercentage"], 100)
        self.assertTrue(self.project.DeleteRenderJob(first))
        self.assertFalse(self.project.DeleteRenderJob(first))

    def test_an_empty_custom_name_rejects_every_setting(self):
        self.assertFalse(self.project.SetRenderSettings({"TargetDir": "out", "CustomName": ""}))
        self.assertEqual(self.project.AddRenderJob(), "")

    def test_reading_the_render_mode_moves_to_the_deliver_page(self):
        self.project.GetCurrentRenderFormatAndCodec()
        self.assertEqual(self.resolve.GetCurrentPage(), "edit")
        self.project.GetCurrentRenderMode()
        self.assertEqual(self.resolve.GetCurrentPage(), "deliver")

    def test_a_format_without_codecs_cannot_be_chosen(self):
        self.assertTrue(self.project.SetCurrentRenderFormatAndCodec("mov", "ProRes422HQ"))
        self.assertFalse(self.project.SetCurrentRenderFormatAndCodec("wav", ""))
        self.assertEqual(self.project.GetCurrentRenderFormatAndCodec(), {"format": "mov", "codec": "ProRes422HQ"})


if __name__ == "__main__":
    unittest.main()
