"""Granular tools act on exactly what was named, confirm before they destroy, and report what happened."""

import ast
import glob
import inspect
import json
import os
import unittest
from unittest import mock

from src.granular import common
from tests.stub_resolve import StubObject
from tests.test_granular_every_tool import TMP, OnStubResolve, call_tool, problem_in

GRANULAR = os.path.dirname(os.path.abspath(common.__file__))


def imported_by_star():
    return set(common.__all__)


class ModuleShapeTest(unittest.TestCase):
    def test_no_module_rebinds_a_name_it_imported(self):
        """`def load_cloud_project` after importing one replaces the helper for the whole module."""
        clashes = []
        for path in glob.glob(os.path.join(GRANULAR, "*.py")):
            with open(path, encoding="utf-8") as handle:
                body = ast.parse(handle.read()).body
            imported = set()
            for node in body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for name in node.names:
                        imported |= imported_by_star() if name.name == "*" else {(name.asname or name.name).split(".")[0]}
                elif isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in imported:
                    clashes.append(f"{os.path.basename(path)}: {node.name}")
        self.assertEqual(clashes, [])

    def test_no_function_compares_the_proxy_with_none(self):
        """The module-level `resolve` is a proxy object, so `resolve is None` is never true."""
        bad = []
        for path in glob.glob(os.path.join(GRANULAR, "*.py")):
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                own = {n.id for n in ast.walk(func) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                own |= {a.arg for a in func.args.args}
                for n in ast.walk(func):
                    if (isinstance(n, ast.Compare) and getattr(n.left, "id", "") == "resolve"
                            and isinstance(n.ops[0], ast.Is) and "resolve" not in own):
                        bad.append(f"{os.path.basename(path)}: {func.name}")
        self.assertEqual(bad, [])

    def test_no_chained_call_on_an_object_resolve_may_not_give(self):
        bad = []
        may_be_none = {"GetProjectManager", "GetCurrentProject", "GetMediaPool", "GetRootFolder", "GetCurrentFolder"}
        for path in glob.glob(os.path.join(GRANULAR, "*.py")):
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for n in ast.walk(tree):
                if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Call)
                        and getattr(n.value.func, "attr", "") in may_be_none):
                    bad.append(f"{os.path.basename(path)}:{n.lineno}")
        self.assertEqual(bad, [])


class NamesTest(OnStubResolve):
    def setUp(self):
        super().setUp()
        self.world.clips[2].name = "A001.mov"  # the same name in Master and in Day 2

    def wrote(self, *methods):
        return [call for call, _ in self.world.calls if call.split(".")[1] in methods]

    def test_a_clip_name_that_is_not_unique_is_refused(self):
        for tool, extra in (("link_proxy_media", {"proxy_file_path": TMP + "/in.mov"}), ("unlink_proxy_media", {}),
                            ("replace_clip", {"replacement_path": TMP + "/in.mov"}), ("transcribe_audio", {}),
                            ("clear_transcription", {}), ("get_clip_unique_id_by_name", {})):
            with self.subTest(tool):
                answer = json.dumps(self.call(tool, {"clip_name": "A001.mov", **extra}))
                self.assertIn("clip-1", answer)
                self.assertIn("clip-3", answer)
                self.assertIn("Master/Day 2", answer)
        self.assertEqual(self.wrote("LinkProxyMedia", "UnlinkProxyMedia", "ReplaceClip", "TranscribeAudio",
                                    "ClearTranscription"), [])

    def test_a_unique_clip_name_still_works(self):
        self.assertIn("Successfully", self.call("unlink_proxy_media", {"clip_name": "A002.mov"}))
        self.assertEqual(self.call("get_clip_unique_id_by_name", {"clip_name": "A002.mov"})["unique_id"], "clip-2")

    def test_a_folder_name_that_is_not_unique_is_refused_and_a_path_works(self):
        inner = self.world.folder("folder-inner", "Day 1", [])
        self.world.day_2.answers["GetSubFolderList"] = [inner]
        self.assertIn("Master/Day 2/Day 1", self.call("clear_folder_transcription", {"folder_name": "Day 1"}))
        self.assertEqual(self.wrote("ClearTranscription"), [])
        self.assertIn("Successfully", self.call("clear_folder_transcription", {"folder_name": "Master/Day 2/Day 1"}))
        self.assertEqual(self.wrote("ClearTranscription"), ["Folder.ClearTranscription"])

    def test_a_bin_called_root_is_not_taken_for_the_whole_pool(self):
        self.world.day_1.name = "Root"
        seen = []
        self.world.day_1.answers["ClearTranscription"] = lambda: seen.append("Day 1") or True
        self.world.master.answers["ClearTranscription"] = lambda: seen.append("Master") or True
        self.call("clear_folder_transcription", {"folder_name": "root"})
        self.call("clear_folder_transcription", {"folder_name": "Root"})
        self.call("clear_folder_transcription", {"folder_name": "Master"})
        self.assertEqual(seen, ["Master"], "'root' names both the pool and a bin")
        self.call("clear_folder_transcription", {"folder_name": "Master/Root"})
        self.assertEqual(seen, ["Master", "Day 1"])


class WholeSetTest(OnStubResolve):
    def called(self, method):
        return [args for call, args in self.world.calls if call.split(".")[1] == method]

    def test_one_unknown_target_stops_the_whole_call(self):
        cases = (
            ("timeline_delete_clips", {"clip_ids": ["item-1", "gone"]}, "DeleteClips"),
            ("timeline_set_clips_linked", {"clip_ids": ["item-1", "gone"], "linked": True}, "SetClipsLinked"),
            ("timeline_create_compound_clip", {"clip_ids": ["item-1", "gone"]}, "CreateCompoundClip"),
            ("timeline_create_fusion_clip", {"clip_ids": ["item-1", "gone"]}, "CreateFusionClip"),
            ("delete_timelines_by_id", {"timeline_ids": ["timeline-2", "gone"]}, "DeleteTimelines"),
            ("delete_media_pool_folders", {"folder_names": ["Day 1", "gone"]}, "DeleteFolders"),
            ("move_media_pool_folders", {"folder_names": ["Day 1", "gone"], "target_folder_path": "Master/Day 2"},
             "MoveFolders"),
        )
        for tool, arguments, method in cases:
            with self.subTest(tool):
                answer = self.call(tool, arguments)
                self.assertIn("gone", str(answer.get("error")))
                self.assertFalse(answer.get("success"))
                self.assertEqual(self.called(method), [])

    def test_the_compound_tools_stop_on_one_unknown_id_too(self):
        import src.server as server
        for tool, action, params, method in (
                ("timeline", "delete_clips", {"clip_ids": ["item-1", "gone"]}, "DeleteClips"),
                ("timeline", "set_clips_linked", {"clip_ids": ["item-1", "gone"], "linked": True}, "SetClipsLinked"),
                ("timeline_ai", "analyze_dolby_vision", {"clip_ids": ["item-1", "gone"]}, "AnalyzeDolbyVision"),
                ("media_pool", "delete_timelines", {"timeline_ids": ["timeline-2", "gone"]}, "DeleteTimelines")):
            answer = inspect.unwrap(getattr(server, tool))(action, params)
            self.assertIn("gone", answer["error"]["message"], tool)
            self.assertEqual(self.called(method), [], tool)

    def test_a_delete_resolve_refuses_is_not_counted_as_done(self):
        for method, tool, arguments in (
                ("DeleteTimelines", "delete_timelines_by_id", {"timeline_ids": ["timeline-2"]}),
                ("DeleteClips", "delete_media_pool_clips", {"clip_ids": ["clip-1"]}),
                ("DeleteFolders", "delete_media_pool_folders", {"folder_names": ["Day 1"]})):
            with self.subTest(tool):
                self.world.pool.answers[method] = False
                answer = self.call(tool, arguments)
                self.assertEqual((answer["success"], answer["deleted_count"]), (False, 0))
        self.world.current.answers["DeleteClips"] = False
        answer = self.call("timeline_delete_clips", {"clip_ids": ["item-1"]})
        self.assertEqual((answer["success"], answer["deleted"]), (False, 0))

    def test_folder_names_resolve_in_the_whole_pool_not_the_bin_on_screen(self):
        self.world.pool.answers["GetCurrentFolder"] = self.world.day_2
        self.call("delete_media_pool_folders", {"folder_names": ["Day 1"]})
        self.assertEqual(self.called("DeleteFolders"), [([self.world.day_1],)])

    def test_a_deletion_asks_before_it_happens(self):
        cases = {
            "delete_media_pool_clips": {"clip_ids": ["clip-1"]},
            "delete_timelines_by_id": {"timeline_ids": ["timeline-2"]},
            "delete_media_pool_folders": {"folder_names": ["Day 1"]},
            "timeline_delete_track": {"track_type": "video", "track_index": 1},
            "graph_reset_all_grades": {},
            "graph_apply_grade_from_drx": {"drx_path": self.tmp + "/in.drx"},
            "replace_clip": {"clip_name": "A001.mov", "replacement_path": self.tmp + "/in.mov"},
            "replace_media_pool_clip": {"clip_id": "clip-1", "new_file_path": self.tmp + "/in.mov"},
            "replace_media_pool_clip_preserve_sub_clip": {"clip_id": "clip-1", "file_path": self.tmp + "/in.mov"},
            "link_clip_full_resolution_media": {"clip_id": "clip-1", "full_res_media_path": self.tmp + "/in.mov"},
            "remove_clip_motion_blur": {"clip_id": "clip-1"},
            "folder_remove_motion_blur": {},
            "generate_speech": {"text_input": "Hello"},
        }
        writes = {"DeleteClips", "DeleteTimelines", "DeleteFolders", "DeleteTrack", "ResetAllGrades",
                  "ApplyGradeFromDRX", "ReplaceClip", "ReplaceClipPreserveSubClip", "LinkFullResolutionMedia",
                  "RemoveMotionBlur", "GenerateSpeech"}
        for tool, arguments in cases.items():
            with self.subTest(tool):
                self.world.calls.clear()
                answer = call_tool(tool, arguments)
                self.assertEqual(answer.get("status"), "confirmation_required", answer)
                self.assertFalse(writes & {call.split(".")[1] for call, _ in self.world.calls})
                done = call_tool(tool, {**arguments, "confirm_token": answer["confirm_token"]})
                self.assertIsNone(problem_in(done), done)
                self.assertTrue(writes & {call.split(".")[1] for call, _ in self.world.calls})

    def test_copy_grades_confirms_the_clips_not_their_positions(self):
        arguments = {"target_item_indices": [1], "acknowledge_trap": True}
        token = call_tool("ti_copy_grades", arguments)["confirm_token"]
        self.world.items[1:3] = [self.world.items[2], self.world.items[1]]
        self.world.current.answers["GetItemListInTrack"] = lambda kind, index: list(self.world.items)
        answer = call_tool("ti_copy_grades", {**arguments, "confirm_token": token})
        self.assertIn("error", answer)
        self.assertEqual(self.called("CopyGrades"), [])


class ReadbackTest(OnStubResolve):
    def test_duplicate_leaves_the_original_current(self):
        answer = self.call("timeline_duplicate")
        self.assertTrue(answer["success"], answer)
        self.assertEqual(answer["unique_id"], "timeline-3")
        self.assertEqual(self.world.current.uid, "timeline-1")

    def test_a_switch_that_did_not_take_is_a_failure(self):
        self.world.project.answers["SetCurrentTimeline"] = True
        self.assertIn("Failed", self.call("set_current_timeline", {"name": "Cut B"}))

    def test_two_timelines_with_one_name_are_refused(self):
        self.world.timelines[1].name = "Cut A"
        self.assertIn("timeline-2", self.call("set_current_timeline", {"name": "Cut A"}))

    def test_a_seek_that_did_not_take_is_a_failure(self):
        self.world.current.answers["SetCurrentTimecode"] = True
        answer = self.call("timeline_set_current_timecode", {"timecode": "01:00:02:00"})
        self.assertEqual((answer["success"], answer["actual"]), (False, "01:00:00:00"))

    def test_a_seek_whose_position_cannot_be_read_says_so(self):
        self.world.current.answers["GetCurrentTimecode"] = None
        answer = self.call("timeline_set_current_timecode", {"timecode": "01:00:02:00"})
        self.assertEqual((answer["success"], answer["verified"]), (True, None))
        self.assertIn("did not say where the playhead is", answer["unverified"])

    def test_still_grabs_report_what_came_back(self):
        self.world.current.answers["GrabAllStills"] = []
        self.assertFalse(self.call("timeline_grab_all_stills")["success"])
        self.world.current.answers["GrabStill"] = False
        self.assertFalse(self.call("timeline_grab_still")["success"])

    def test_inserts_resolve_refuses_are_failures(self):
        for tool, arguments, method in (
                ("timeline_insert_generator", {"generator_name": "x"}, "InsertGeneratorIntoTimeline"),
                ("timeline_insert_title", {"title_name": "x"}, "InsertTitleIntoTimeline")):
            self.world.current.answers[method] = False
            self.assertFalse(self.call(tool, arguments)["success"], tool)

    def test_a_generator_length_is_refused_before_anything_is_inserted(self):
        answer = self.call("timeline_insert_generator", {"generator_name": "x", "duration": 24})
        self.assertIn("duration", answer["error"])
        self.assertNotIn("Timeline.InsertGeneratorIntoTimeline", [c for c, _ in self.world.calls])

    def test_a_reel_name_resolve_ignores_is_not_a_success(self):
        clip = self.world.clips[0]
        clip.answers["SetClipProperty"] = True
        clip.answers["SetMetadata"] = True
        for tool, arguments in (
                ("set_clip_property", {"clip_id": "clip-1", "property_name": "Reel Name", "property_value": "R1"}),
                ("set_clip_metadata", {"clip_id": "clip-1", "metadata": {"Reel Name": "R1"}})):
            answer = self.call(tool, arguments)
            self.assertFalse(answer.get("success"), answer)
            self.assertIn("Reel Name", str(answer.get("error")))

    def test_replacing_a_clip_forgets_the_analysis_of_the_old_file(self):
        clip = self.world.clips[0]
        path = {"now": "/media/old.mov"}
        clip.answers["GetClipProperty"] = lambda key="": path["now"] if key == "File Path" else ""
        clip.answers["GetMediaId"] = lambda: "id of " + path["now"]
        clip.answers["ReplaceClip"] = lambda new: path.update(now=new) or True
        from src.granular import media_pool_item
        for tool, arguments in (("replace_clip", {"clip_name": "A001.mov", "replacement_path": TMP + "/in.mov"}),
                                ("replace_media_pool_clip", {"clip_id": "clip-1", "new_file_path": TMP + "/in.mov"})):
            path["now"] = "/media/old.mov"
            with mock.patch.object(media_pool_item, "_mark_analysis_registry_stale", return_value={}) as stale:
                self.call(tool, arguments)
            self.assertEqual(stale.call_args.kwargs["source_file"], "/media/old.mov", tool)
            self.assertEqual(stale.call_args.kwargs["media_id"], "id of /media/old.mov", tool)

    def test_both_replace_tools_pass_on_a_changed_clip_setting(self):
        clip = self.world.clips[0]
        for tool, arguments in (("replace_clip", {"clip_name": "A001.mov", "replacement_path": TMP + "/in.mov"}),
                                ("replace_media_pool_clip", {"clip_id": "clip-1", "new_file_path": TMP + "/in.mov"})):
            for idt_after, warns in (("", True), ("ACEScct - CSC", False)):
                now = {"File Path": "/media/old.mov", "IDT": "ACEScct - CSC"}
                clip.answers["GetClipProperty"] = lambda key="", now=now: now.get(key) if key else dict(now)
                clip.answers["ReplaceClip"] = (
                    lambda new, now=now, idt=idt_after: now.update({"File Path": new, "IDT": idt}) or True)
                answer = str(self.call(tool, arguments))
                self.assertEqual("IDT was 'ACEScct - CSC', now blank" in answer, warns, (tool, answer))


class ValuesTest(OnStubResolve):
    def properties(self):
        return self.world.items[0].properties

    def test_item_properties_use_resolves_own_keys_and_units(self):
        self.call("set_timeline_item_composite", {"timeline_item_id": "item-1", "composite_mode": "Screen",
                                                  "opacity": 0.5})
        self.call("set_timeline_item_transform", {"timeline_item_id": "item-1", "property_name": "Rotation",
                                                  "property_value": 5.0})
        self.call("set_timeline_item_retime", {"timeline_item_id": "item-1", "process": "OpticalFlow"})
        self.assertEqual({k: self.properties().get(k) for k in
                          ("CompositeMode", "Opacity", "RotationAngle", "RetimeProcess")},
                         {"CompositeMode": 5, "Opacity": 50.0, "RotationAngle": 5.0, "RetimeProcess": 3})

    def test_a_speed_goes_through_the_speed_call(self):
        self.call("set_timeline_item_retime", {"timeline_item_id": "item-1", "speed": 0.5})
        self.assertIn(("TimelineItem.SetSpeed", ({"Percentage": 50.0},)), self.world.calls)

    def test_a_speed_this_build_cannot_set_is_refused_before_the_process_is(self):
        item = self.world.items[0]
        with mock.patch.object(common, "has_method", lambda obj, name: not (obj is item and name == "SetSpeed")):
            answer = self.call("set_timeline_item_retime",
                               {"timeline_item_id": "item-1", "speed": 0.5, "process": "OpticalFlow"})
        self.assertIn("21.1", answer)
        self.assertNotIn("RetimeProcess", self.properties())

    def test_a_blend_mode_resolve_has_no_number_for_is_refused(self):
        self.assertIn("Luminosity", self.call("set_timeline_item_composite", {
            "timeline_item_id": "item-1", "composite_mode": "Luminosity"}))
        self.assertNotIn("CompositeMode", self.properties())

    def test_tools_for_video_items_work_where_items_have_no_type_call(self):
        """GetType arrived in 21.1; the item was found on a video track, which is the answer."""
        real = StubObject.__getattr__

        def without_type(obj, name):
            if name == "GetType" and obj.kind == "TimelineItem":
                raise AttributeError(name)
            return real(obj, name)
        with mock.patch.object(StubObject, "__getattr__", without_type):
            self.assertIn("Successfully", self.call("set_timeline_item_transform", {
                "timeline_item_id": "item-1", "property_name": "Pan", "property_value": 5.0}))
            from src.granular import timeline_item
            answer = timeline_item.get_timeline_item_properties("item-1")
        self.assertEqual(answer["type"], "video")
        self.assertIn("transform", answer)

    def test_every_colour_is_cleared_when_asked(self):
        """No colour means every flag; markers have to be named, or "All" said."""
        for tool, arguments, method in (
                ("clear_clip_flags", {"clip_id": "clip-1"}, "ClearFlags"),
                ("ti_clear_flags", {}, "ClearFlags"),
                ("delete_clip_markers_by_color", {"clip_id": "clip-1", "color": "All"}, "DeleteMarkersByColor"),
                ("ti_delete_markers_by_color", {"color": "All"}, "DeleteMarkersByColor"),
                ("timeline_delete_markers_by_color", {"color": "All"}, "DeleteMarkersByColor")):
            with self.subTest(tool):
                self.world.calls.clear()
                for owner in (self.world.clips[0], self.world.items[0], self.world.current):
                    owner.answers.update(GetFlagList=[], GetMarkers={})
                self.assertTrue(self.call(tool, arguments)["success"])
                self.assertIn(("All",), [args for call, args in self.world.calls if call.endswith(method)])

    def test_a_take_without_a_range_is_the_whole_clip(self):
        self.call("ti_add_take", {"media_pool_item_id": "clip-2"})
        self.call("ti_add_take", {"media_pool_item_id": "clip-2", "start_frame": 5, "end_frame": 20})
        self.assertEqual([args[1:] for call, args in self.world.calls if call == "TimelineItem.AddTake"],
                         [(), (5, 20)])

    def test_cache_state_keeps_auto_apart_from_on(self):
        answer = self.call("ti_get_cache_status")
        self.assertEqual(answer["fusion_output_cache"], "auto")

    def test_audio_sync_channel_and_missing_constants_are_refused(self):
        for channel in (0, -3, True):
            answer = self.call("auto_sync_audio", {"clip_ids": ["clip-1", "clip-2"], "channel_number": channel})
            self.assertIn("channel_number", str(answer.get("error")), channel)
        with mock.patch("src.utils.enum_settings.api_constant", return_value=None):
            settings, error = common._build_audio_sync_settings(self.world.resolve, sync_mode="waveform")
        self.assertIsNone(settings)
        self.assertIn("AUDIO_SYNC_MODE", error["error"])

    def test_a_record_frame_before_the_timeline_is_refused(self):
        row = {"record_frame": -5}
        self.assertIn("before", common._normalize_record_frame(row, 0, 86400)[1]["error"])
        full = {"clip_id": "clip-1", "start_frame": 0, "end_frame": 9, "record_frame": 5, "track_index": 1}
        for mode, refused in (("relative", True), ("absolute", False)):
            _, error = common._build_append_clip_info_dict(
                self.world.master, {**full, "record_frame_mode": mode}, 0, None, timeline=self.world.current)
            self.assertEqual("start frame" in str(error), refused, mode)
        self.assertEqual(common._normalize_record_frame({"record_frame": 5}, 0, 86400), (86405, None))
        self.assertEqual(common._normalize_record_frame({"record_frame": 5}, 0, 0), (5, None))

    def test_drop_frame_comes_from_the_project_not_the_rate(self):
        from src.utils.project_properties import get_timeline_format_settings
        project, settings = self.world.project, {"timelineFrameRate": "29.97"}
        project.answers["GetSetting"] = lambda key="": settings.get(key, "") if key else dict(settings)
        for stored, want in (("0", False), ("1", True), ("", None)):
            settings["timelineDropFrameTimecode"] = stored
            self.assertIs(get_timeline_format_settings(project)["isDropFrame"], want, stored)

    def test_the_thumbnail_is_returned_with_its_size(self):
        answer = self.call("timeline_get_current_clip_thumbnail")
        self.assertEqual((answer["image_width"], answer["image_height"], answer["format"]), (2, 1, "RGB 8 bit"))
        self.assertEqual(answer["data"], "AAAAAAAA")

    def test_a_multicam_track_count_is_bounded(self):
        from src.granular.media_pool import _ensure_timeline_tracks_for_multicam as ensure
        self.assertFalse(ensure(self.world.current, "video", 5000)["success"])
        self.world.current.answers["GetTrackCount"] = 1  # AddTrack says yes and adds nothing
        self.assertFalse(ensure(self.world.current, "video", 3)["success"])
        self.world.current.answers["GetTrackCount"] = lambda kind: len(
            [c for c, _ in self.world.calls if c == "Timeline.AddTrack"])
        self.world.calls.clear()
        self.assertEqual(ensure(self.world.current, "video", 3)["count"], 3)


class FreeEditionTest(OnStubResolve):
    def test_the_compound_tools_refuse_them_too(self):
        import src.server as server
        self.world.resolve.answers["GetProductName"] = "DaVinci Resolve"
        for tool, action, params in (("media_pool_item", "transcribe_audio", {"clip_id": "clip-1"}),
                                     ("folder", "transcribe_audio", {}), ("timeline_ai", "create_subtitles", {})):
            answer = inspect.unwrap(getattr(server, tool))(action, params)
            self.assertEqual(answer["error"]["code"], "STUDIO_ONLY", tool)

    CALLS = (("transcribe_audio", {"clip_name": "A001.mov"}), ("transcribe_clip_audio", {"clip_id": "clip-1"}),
             ("transcribe_folder_audio", {"folder_name": "Day 1"}), ("timeline_create_subtitles_from_audio", {}))

    def test_speech_calls_are_refused_where_they_would_open_a_dialog(self):
        self.world.resolve.answers["GetProductName"] = "DaVinci Resolve"
        for tool, arguments in self.CALLS:
            with self.subTest(tool):
                self.assertIn("Studio", str(self.call(tool, arguments)))
        self.assertFalse({"TranscribeAudio", "CreateSubtitlesFromAudio"}
                         & {call.split(".")[1] for call, _ in self.world.calls})

    def test_an_edition_that_cannot_be_read_does_not_block_the_call(self):
        self.world.resolve.answers["GetProductName"] = None
        for tool, arguments in self.CALLS:
            with self.subTest(tool):
                self.assertNotIn("Studio", str(self.call(tool, arguments)))


class StaleHandleTest(OnStubResolve):
    def test_objects_resolve_will_not_give_are_reported_not_raised(self):
        from tests.test_granular_every_tool import EXAMPLES
        breaks = (
            (self.world.resolve, "GetProjectManager"),
            (self.world.one("ProjectManager"), "GetCurrentProject"),
            (self.world.project, "GetMediaPool"),
            (self.world.pool, "GetRootFolder"),
            (self.world.pool, "GetCurrentFolder"),
        )
        for owner, method in breaks:
            before = owner.answers.get(method, self)
            owner.answers[method] = None
            crashed = []
            for name in sorted(common.mcp._tool_manager._tools):
                answer = self.call(name, EXAMPLES.get(name))
                if "CRASHED" in str(answer) and "NoneType" in str(answer):
                    crashed.append(f"{name}: {answer}")
            if before is self:
                del owner.answers[method]
            else:
                owner.answers[method] = before
            self.assertEqual(crashed, [], f"{method} answering None")


class LutStagingTest(unittest.TestCase):
    def test_staging_a_lut_never_replaces_another_one_of_that_name(self):
        import shutil
        import tempfile
        from src.utils import lut_paths
        root = os.path.realpath(tempfile.mkdtemp(prefix="lut-stage-"))
        self.addCleanup(shutil.rmtree, root, True)
        files = {}
        for job in ("a", "b"):
            os.makedirs(os.path.join(root, job))
            files[job] = os.path.join(root, job, "show.cube")
            with open(files[job], "w", encoding="utf-8") as handle:
                handle.write(f"LUT_3D_SIZE 2\n# {job}\n")
        master = os.path.join(root, "master")
        os.makedirs(master)
        with mock.patch.object(lut_paths, "master_lut_dir", lambda: master):
            first = lut_paths.ensure_lut_in_master(files["a"])
            second = lut_paths.ensure_lut_in_master(files["b"])
            again = lut_paths.ensure_lut_in_master(files["a"])
        self.assertEqual(first, again)
        self.assertNotEqual(first, second)
        for name, job in ((first, "a"), (second, "b")):
            with open(os.path.join(master, name), encoding="utf-8") as handle:
                self.assertIn(f"# {job}", handle.read())


if __name__ == "__main__":
    unittest.main()
