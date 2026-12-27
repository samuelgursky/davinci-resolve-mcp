"""Single actions whose answer did not match what happened. Each has a control that must keep working."""
import asyncio
import json
import math
import os
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from src import server
from src.utils import media_analysis, timeline_brain_db
from tests.fake_resolve import FakeResolve
from tests.test_fusion_add_keyframe_stray_key import _Input, _Spline, _Tool, _keyframe
from tests.test_bulk_match_to_hero import _ProjectStub, _TimelineItemStub, _TimelineStub
from tests.test_fusion_node_ops import FakeComp, _dispatch
from tests.test_honest_results import ITEM, OnFakeResolve


class TimelineTest(OnFakeResolve):
    def test_an_unknown_id_does_not_fall_back_to_the_name(self):
        other = self.resolve.project.add_timeline("Other")
        result = server.timeline("set_current", {"id": "gone", "name": "Other"})
        self.assertIn("error", result)
        self.assertEqual(self.resolve.timeline.name, "Cut")
        result = server.timeline("set_current", {"id": other.uid, "name": "Cut"})
        self.assertEqual(result["error"]["code"], "TIMELINE_SELECTOR_MISMATCH")
        self.assertIs(server.timeline("set_current", {"id": other.uid})["verified"], True)
        self.assertEqual(self.resolve.timeline.name, "Other")

    def test_several_properties_are_judged_one_by_one(self):
        self.resolve.timeline.add_item("A", 86400, 48, uid="item-1",
                                       clip=self.resolve.project.root.add_clip("A", "/a.mov"))
        self.resolve.answer("TimelineItem.SetProperty", False, times=1)
        result = server.timeline_item("set_transform", {**ITEM, "Pan": 5.0, "Tilt": 2.0})
        self.assertEqual((result["success"], result["partial"], result["verified"]), (True, True, False))
        self.assertEqual(sorted((result["Pan"], result["Tilt"])), [False, True])
        self.resolve.answer("TimelineItem.SetProperty", False)
        result = server.timeline_item("set_transform", {**ITEM, "Pan": 9.0})
        self.assertFalse(result["success"])
        self.resolve.normal("TimelineItem.SetProperty")
        self.assertIs(server.timeline_item("set_transform", {**ITEM, "Pan": 9.0})["verified"], True)

    def test_an_export_that_wrote_nothing_is_a_failure(self):
        target = os.path.join(self.tmp, "out.edl")
        self.resolve.timeline.Export = lambda path, *args: open(path, "w", encoding="utf-8").close() or True
        result = server.timeline("export_timeline_checked", {"path": target, "type": "EXPORT_EDL", "overwrite": True})
        self.assertFalse(result.get("success"), result)
        self.assertEqual(result["error"]["code"], "EXPORT_EMPTY")

    def test_clip_where_takes_a_pin_and_refuses_filters_that_are_not_an_object(self):
        clip = self.resolve.project.root.add_clip("A", "/a.mov")
        self.resolve.timeline.add_item("A", 86400, 48, clip=clip)
        result = server.timeline("clip_where", {"timeline_name": "Cut", "track_type": "video"})
        self.assertTrue(result.get("success", "error" not in result), result)
        result = server.timeline("clip_where", {"filters": ["name"]})
        self.assertEqual(result["error"]["code"], "INVALID_FILTERS")
        with mock.patch.object(server._clip_query, "validate_filters",
                               return_value=(False, ["nmae", "track_index: must be a number, not 'one'"])):
            message = server.timeline("clip_where", {"filters": {"nmae": "x"}})["error"]["message"]
        self.assertNotIn("Unknown", message)
        self.assertIn("nmae; track_index: must be a number", message)

    def test_a_pin_that_raises_does_not_leave_the_session_nested(self):
        depth = server._call_depth.get()
        with mock.patch.object(server._CallScope, "_pin", side_effect=RuntimeError("bridge lost")):
            with self.assertRaises(RuntimeError):
                server._CallScope("timeline", "get_name", ("get_name", {"timeline_id": "x"}), {})
        self.assertEqual(server._call_depth.get(), depth)
        scope = server._CallScope("timeline", "get_name", ("get_name", {"timeline_name": "Cut"}), {})
        self.addCleanup(scope.close)
        self.assertTrue(scope.outer)
        self.assertIsNone(scope.error)


class RoundtripDryRunTest(OnFakeResolve):
    def test_a_dry_run_does_not_import_a_file_that_is_already_there(self):
        target = os.path.join(self.tmp, "old.xml")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("<xmeml/>")
        for params in ({"path": target, "overwrite": True}, {}):
            with mock.patch.object(server, "_import_timeline_checked") as imported, \
                    mock.patch.object(server.tempfile, "mkdtemp") as made:
                project = self.resolve.project
                result = server._probe_interchange_roundtrip(
                    project, project.GetMediaPool(), project.GetCurrentTimeline(),
                    {"type": "EXPORT_FCP_7_XML", "dry_run": True, **params})
            self.assertTrue(result.get("success"), result)
            imported.assert_not_called()
            made.assert_not_called()
        self.assertEqual(self.resolve.calls["Timeline.Export"], 0)


class CreateFromClipInfosTest(OnFakeResolve):
    def setUp(self):
        super().setUp()
        self.clip = self.resolve.project.root.add_clip("A", "/a.mov", uid="pool-1")
        self.rows = [{"clip_id": "pool-1", "start_frame": 0, "end_frame": 10, "record_frame": 0},
                     {"clip_id": "pool-1", "start_frame": 0, "end_frame": 10, "record_frame": 20}]

    def create(self):
        return server.media_pool("create_timeline_from_clips", {"name": "New", "clip_infos": self.rows})

    def names(self):
        return [timeline.name for timeline in self.resolve.project.timelines]

    def test_a_failure_takes_the_empty_timeline_back(self):
        self.resolve.answer("MediaPool.AppendToTimeline", [])
        self.assertIn("error", self.create())
        self.assertEqual((self.names(), self.resolve.timeline.name), (["Cut"], "Cut"))

    def test_a_bad_row_takes_the_empty_timeline_back(self):
        real, seen = server._build_append_clip_info_dict, []

        def second_fails(*args, **kwargs):
            seen.append(1)
            return real(*args, **kwargs) if len(seen) == 1 else (None, server._err("bad row"))
        with mock.patch.object(server, "_build_append_clip_info_dict", second_fails):
            self.assertIn("error", self.create())
        self.assertEqual((self.names(), self.resolve.timeline.name), (["Cut"], "Cut"))

    def test_rows_resolve_dropped_are_counted(self):
        self.rows[1]["record_frame"] = 5  # on top of the first: nothing is placed, an item is still returned
        result = self.create()
        self.assertEqual((result["placed_count"], result["clip_info_count"], result["partial"]), (1, 2, True))
        self.assertEqual((result["success"], result["verified"]), (False, False))
        self.assertEqual(result["error"]["code"], "TIMELINE_BUILD_INCOMPLETE")
        self.assertIn("New", self.names())

    def test_a_full_build_is_verified(self):
        result = self.create()
        self.assertEqual((result["success"], result["verified"], result["placed_count"]), (True, True, 2))
        self.assertEqual(self.resolve.timeline.name, "New")


class ProjectTest(OnFakeResolve):
    def test_a_setting_probe_reports_what_it_could_not_put_back(self):
        project = self.resolve.project
        project.settings["videoBitDepth"] = "8"
        with mock.patch.object(server, "_PROJECT_SETTING_PROBE_KEYS", ("videoBitDepth",)):
            good = server._safe_set_project_settings(project, {"settings": {"videoBitDepth": "10"}})
            self.assertTrue(good["success"], good)
            self.assertEqual(project.settings["videoBitDepth"], "8")
            real = project.SetSetting
            answers = iter([real, lambda key, value: True])
            project.SetSetting = lambda key, value: next(answers)(key, value)
            left = server._safe_set_project_settings(project, {"settings": {"videoBitDepth": "10"}})
        self.assertFalse(left["success"])
        self.assertEqual(left["error"]["code"], "SETTING_NOT_RESTORED")

    def test_a_busy_or_lost_project_manager_is_an_error_not_a_crash(self):
        self.resolve.answer("Resolve.GetProjectManager", None)
        for tool, action in (("project_manager", "list"), ("project_manager_folders", "list"),
                             ("project_manager_cloud", "list"), ("project_manager_database", "get_current"),
                             ("media_storage", "get_volumes")):
            with self.subTest(tool=tool):
                self.assertIn("error", getattr(server, tool)(action, {}))
        self.resolve.normal("Resolve.GetProjectManager")
        self.assertNotIn("error", server.project_manager("list", {}))

    def test_spec_hooks_are_never_handed_to_the_assistant_to_run(self):
        for text in (server._SPEC_HOOKS_REFUSAL, server.project_manager.__doc__):
            self.assertNotIn("ourself", text)
        self.assertIn("must not run", server._SPEC_HOOKS_REFUSAL)
        self.assertIn("--run-hooks", server._SPEC_HOOKS_REFUSAL)  # the person's own way stays named

    def test_a_windows_hook_keeps_its_backslashes(self):
        hook = SimpleNamespace(command=r'C:\tools\sync.exe "D:\My Show\x"', name="h", when="after")
        for platform_name, wanted in (("nt", [r"C:\tools\sync.exe", r"D:\My Show\x"]),
                                      ("posix", ["C:toolssync.exe", r"D:\My Show\x"])):
            with mock.patch.object(server, "os", SimpleNamespace(name=platform_name, environ=os.environ,
                                                                 path=os.path)), \
                    mock.patch.object(server, "safe_run",
                                      return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                server._make_spec_hook_runner()(hook)
            self.assertEqual(run.call_args.args[0], wanted)


class ConnectionTest(unittest.TestCase):
    def test_no_connection_is_not_called_a_wedged_database(self):
        described = {"running": True, "determinable": True, "guidance": "g"}
        with mock.patch.object(server._resolve_runtime, "describe", side_effect=lambda: dict(described)):
            with mock.patch.object(server, "_try_connect", return_value=None):
                result = server.resolve_control("runtime_mode", {})
            self.assertNotIn("WEDGED", result["guidance"])
            self.assertEqual((result["scripting_connected"], result["database_attached"]), (False, None))
            fake = FakeResolve()
            fake.answer("ProjectManager.GetCurrentDatabase", None)
            with mock.patch.object(server, "_try_connect", return_value=True), \
                    mock.patch.object(server, "resolve", fake):
                self.assertIn("WEDGED", server.resolve_control("runtime_mode", {})["guidance"])

    def test_an_answer_from_resolve_outranks_a_process_list_without_it(self):
        described = {"running": False, "determinable": True, "headless": None, "instances": 0, "guidance": "g"}
        with mock.patch.object(server._resolve_runtime, "describe", side_effect=lambda: dict(described)), \
                mock.patch.object(server, "resolve", FakeResolve()):
            for connected, remote, running in ((True, None, True), (None, None, False), (True, "10.0.0.5", False)):
                with self.subTest(connected=connected, remote=remote), \
                        mock.patch.object(server, "_try_connect", return_value=connected), \
                        mock.patch.object(server, "configured_remote_host", return_value=remote):
                    result = server.resolve_control("runtime_mode", {})
                    self.assertIs(result["running"], running)
                    self.assertEqual(result["instances"], None if running else 0)
                    self.assertIs(result["determinable"], not running)

    def test_a_window_that_was_not_activated_is_said_so(self):
        for answer, wanted in (("False\r\n", False), ("True\r\n", True)):
            with mock.patch.object(server.sys, "platform", "win32"), \
                    mock.patch.object(server.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, answer, "")):
                result = server._activate_resolve_window()
            self.assertIs(result["activated"], wanted)
            self.assertEqual(bool(result["error"]), not wanted)

    def test_the_linux_key_press_names_one_window(self):
        with mock.patch.object(server.sys, "platform", "linux"), \
                mock.patch.object(server.shutil, "which", return_value="/usr/bin/xdotool"), \
                mock.patch.object(server.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            server._send_resolve_keystroke_go_to_mark_in()
        self.assertNotIn("%@", run.call_args.args[0])
        self.assertIn("%1", run.call_args.args[0])


class MediaPoolTest(OnFakeResolve):
    def test_many_ids_are_found_in_one_walk(self):
        root = self.resolve.project.root
        for index in range(20):
            root.add_folder(f"Bin {index}").add_clip(f"C{index}", uid=f"c-{index}")
        ids = [f"c-{index}" for index in range(20)]
        self.resolve.accept_only("MediaPool.UnlinkClips")
        server.media_pool("unlink", {"clip_ids": ids})
        self.assertLessEqual(self.resolve.calls["Folder.GetClipList"], 2 * 21)

    def test_a_missing_id_still_stops_the_batch(self):
        self.resolve.project.root.add_clip("C", uid="c-1")
        result = server.media_pool("unlink", {"clip_ids": ["c-1", "gone"]})
        self.assertIn("gone", str(result["error"]))
        self.assertEqual(self.resolve.calls["MediaPool.UnlinkClips"], 0)

    def test_a_link_that_was_there_before_does_not_prove_a_sync(self):
        clips = [self.resolve.project.root.add_clip(name, uid=name) for name in ("v", "a")]
        for clip in clips:
            clip.SetClipProperty("Synced Audio", "old.wav")
        self.resolve.accept_only("MediaPool.AutoSyncAudio")
        self.assertIsNone(server.media_pool("auto_sync_audio", {"clip_ids": ["v", "a"]})["verified"])
        for clip in clips:
            clip.SetClipProperty("Synced Audio", "None")
        self.assertFalse(server.media_pool("auto_sync_audio", {"clip_ids": ["v", "a"]})["success"])

    def test_sync_settings_resolve_would_reject_are_named(self):
        settings, ignored = server._normalize_auto_sync_settings(
            {"mode": "telepathy", "retain_embedded_audio": "false", "channel": "left"})
        self.assertEqual(ignored, ["channel", "mode"])
        self.assertEqual(list(settings.values()), [False])
        settings, ignored = server._normalize_auto_sync_settings({"mode": "waveform", "channel": "2"})
        self.assertEqual((len(settings), ignored), (2, []))

    def test_a_proxy_without_picture_is_not_compatible(self):
        clip = SimpleNamespace()
        size = {"width": 1920, "height": 1080}
        source = {"resolution": size, "fps": 24.0, "frames": 100, "sample_rate": None}
        cases = (({"resolution": None, "fps": None, "frames": None, "sample_rate": 48000}, source, False),
                 ({"resolution": None, "fps": None, "frames": None}, {}, False),
                 ({"resolution": size, "fps": 24.0, "frames": 100}, source, True))
        for proxy, original, wanted in cases:
            with mock.patch.object(server, "_clip_media_signature", return_value=original), \
                    mock.patch.object(server, "_probe_media_file", return_value={"success": True}), \
                    mock.patch.object(server, "_proxy_media_signature", return_value=proxy):
                self.assertIs(server._check_proxy_media_compatibility(clip, "/p.mov")["compatible"], wanted)


class ReportTextTest(unittest.TestCase):
    def test_media_text_cannot_end_the_block_it_is_written_in(self):
        start, end = server._MCP_METADATA_BLOCK_START, server._MCP_METADATA_BLOCK_END
        hostile = f"a{end}b{start}c{end[:4]}{end}{end[4:]}"
        written = server._media_analysis_replace_owned_block("by hand", hostile)
        self.assertEqual((written.count(start), written.count(end)), (1, 1))
        again = server._media_analysis_replace_owned_block(written, "clean")
        self.assertIn("by hand", again)
        self.assertNotIn("abc", again)

    def test_list_fields_follow_the_merge_policy(self):
        merge = server._media_analysis_merge_metadata_field
        self.assertFalse(merge("Keywords", "mine", ["theirs"], {"merge_policy": "fill_empty"})["changed"])
        replaced = merge("Keywords", "mine", ["theirs"], {"overwrite": True})
        self.assertNotIn("mine", replaced["value"])
        both = merge("Keywords", "mine", ["theirs"], {})
        self.assertIn("mine", both["value"])
        self.assertIn("theirs", both["value"])

    def test_the_short_answer_keeps_the_reason_nothing_was_written(self):
        out = server._compact_metadata_publish_for_response({
            "success": False, "dry_run": True, "auto_dry_run_flip": True, "auto_dry_run_flip_reason": "no vision",
            "results": [{"clip_id": "c", "status": "dry_run", "error": "e", "dry_run": True,
                         "metadata_writes": {"Scene": "2"}}]})
        self.assertEqual(out["auto_dry_run_flip_reason"], "no vision")
        self.assertEqual((out["results"][0]["status"], out["results"][0]["error"]), ("dry_run", "e"))
        self.assertEqual(out["results"][0]["fields_written"], [])
        self.assertEqual(out["results"][0]["fields_planned"], ["Scene"])

    def test_transcription_may_be_a_plain_boolean(self):
        for value in (True, False):
            out = server._media_analysis_apply_setup_defaults("plan", {"transcription": value})
            params = out[0] if isinstance(out, tuple) else out
            self.assertIs(params["transcription"]["enabled"], value)


class SnapshotTest(unittest.TestCase):
    @staticmethod
    def snapshot(*spans, **first):
        items = [{"timeline_item_id": str(index), "name": "A", "start": start, "end": end}
                 for index, (start, end) in enumerate(spans)]
        items[0].update(first)
        return {"tracks": {"video": {"track_count": 1, "tracks": [
            {"track_index": 1, "item_count": len(items), "items": items}]}}}

    def test_an_item_inside_another_leaves_no_gap(self):
        found = server._detect_gaps_overlaps_from_snapshot(self.snapshot((0, 100), (10, 20), (100, 120)))
        self.assertEqual(found["gaps"], [])
        self.assertEqual([row["duration"] for row in found["overlaps"]], [10])
        found = server._detect_gaps_overlaps_from_snapshot(self.snapshot((0, 100), (110, 120)))
        self.assertEqual([row["duration"] for row in found["gaps"]], [10])

    def test_a_snapshot_that_failed_matches_nothing(self):
        good = self.snapshot((0, 10))
        self.assertIsNot(server._compare_timeline_snapshots({"error": "x"}, {"error": "x"})["match"], True)
        self.assertIs(server._compare_timeline_snapshots(good, good)["match"], True)
        unread = self.snapshot((0, 10))
        unread["tracks"]["video"]["tracks"][0].update(item_count=None, items=[])
        self.assertIsNot(server._compare_timeline_snapshots(unread, unread)["match"], True)

    def test_the_same_name_from_another_file_is_a_difference(self):
        left, right = self.snapshot((0, 10), file_path="/a/A.mov"), self.snapshot((0, 10), file_path="/b/A.mov")
        self.assertIs(server._compare_timeline_snapshots(left, right)["match"], False)

    def test_index_zero_is_not_the_current_timeline(self):
        project = FakeResolve().project
        self.assertNotIn(project.current, server._timeline_by_selector(project, {"left_timeline_index": 0}, prefix="left"))
        self.assertIn(project.current, server._timeline_by_selector(project, {"left_timeline_index": 1}, prefix="left"))

    def test_an_item_without_a_place_is_described(self):
        def item(start, end):
            return SimpleNamespace(GetName=lambda: "x", GetUniqueId=lambda: "1", GetStart=lambda: start,
                                   GetEnd=lambda: end, GetDuration=lambda: None, GetMediaPoolItem=lambda: None)
        found = server._describe_track_items([item(None, None), item(0, 10), item(10, 20), item(8, 12)], "video")
        self.assertEqual([row["kind"] for row in found], ["generator", "generator", "generator", "transition"])

    def test_linux_drives_are_looked_for_by_name(self):
        for path, wanted in (("/mnt/raid/show/a.mov", "/mnt/raid"), ("/media/sam/CARD/a.mov", "/media/sam/CARD"),
                             ("/run/media/sam/CARD/a.mov", "/run/media/sam/CARD"), ("/Volumes/X/a.mov", "/Volumes/X")):
            self.assertEqual(server._media_path_volume_root(path), wanted)


class SetupTest(unittest.TestCase):
    def test_an_empty_list_of_keys_clears_nothing(self):
        for keys in ([], "", " , "):
            with self.subTest(keys=keys), mock.patch.object(server, "_write_media_analysis_preferences") as write:
                self.assertEqual(server._setup_clear_defaults(keys, True)["error"]["code"], "EMPTY_KEYS")
                write.assert_not_called()
        self.assertNotIn("error", server._setup_clear_defaults("all", True))
        self.assertNotIn("error", server._setup_clear_defaults(["default_depth"], True))

    def test_update_choices_are_not_cleared_over_an_unreadable_file(self):
        with mock.patch.object(server, "_setup_update_state_strict", side_effect=server.ConfigParseError("bad")):
            with mock.patch.object(server, "clear_update_prompt_preferences") as clear:
                self.assertIn("error", server._setup_clear_defaults(["updates.prompt_preferences"], False))
                clear.assert_not_called()

    def test_ask_is_a_choice_and_zero_is_a_value(self):
        for key in ("vision_default", "transcription_default", "slate_detection_default"):
            change = server._setup_set_media_analysis_defaults({key: "ask"}, True)
            self.assertEqual(change["after"][key], "ask", change)
        change = server._setup_set_media_analysis_defaults({"timed_markers_default": 0}, True)
        self.assertNotIn("timed_markers_default", change.get("cleared", []))
        self.assertIs(server._setup_set_media_analysis_defaults({"timed_markers_default": "unset"}, True)["recognized"],
                      True)

    def test_a_sampling_rate_must_be_a_finite_number(self):
        for rate in (math.nan, math.inf, "nan"):
            self.assertIn("error", server._setup_set_media_analysis_defaults({"sampling_frames_per_minute": rate}, True))
        self.assertNotIn("error", server._setup_set_media_analysis_defaults({"sampling_frames_per_minute": 4}, True))
        self.assertEqual(server._setup_positive_float(math.nan, 2.0), 2.0)


class FusionTest(unittest.TestCase):
    def test_an_empty_clip_selector_is_refused(self):
        for params in ({"timeline_item": {}}, {"clip_id": ""}):
            result = server._get_timeline_item_for_fusion(params)
            self.assertEqual(result[1]["error"]["code"], "EMPTY_SELECTOR")
            self.assertTrue(server._has_fusion_timeline_scope(params))
        self.assertFalse(server._has_fusion_timeline_scope({}))

    def test_an_input_that_kept_its_old_value_is_not_a_success(self):
        comp = FakeComp()
        tool, values = comp.add("Blur1"), {"Size": 1.0}
        tool.GetInput = lambda name, *time: values.get(name)
        tool.SetInput = lambda name, value, *time: None
        result = _dispatch(comp, "set_input", {"tool_name": "Blur1", "input_name": "Size", "value": 5.0})
        self.assertEqual((result["success"], result["error"]["code"]), (False, "WRITE_NOT_APPLIED"))
        tool.SetInput = lambda name, value, *time: values.update({name: value})
        result = _dispatch(comp, "set_input", {"tool_name": "Blur1", "input_name": "Size", "value": 5.0})
        self.assertEqual((result["success"], result["verified"]), (True, True))

    def test_connect_uses_the_named_output(self):
        comp = FakeComp()
        target, source = comp.add("Merge1"), comp.add("Split1")
        outputs = [SimpleNamespace(GetAttrs=lambda name=name: {"OUTS_ID": name}) for name in ("Output", "Alpha")]
        source.GetOutputList = lambda: dict(enumerate(outputs, 1))
        fed = []
        target.ConnectInput = lambda name, feed: fed.append(feed) or True
        params = {"target_tool": "Merge1", "input_name": "Foreground", "source_tool": "Split1"}
        _dispatch(comp, "connect", {**params, "output_name": "Alpha"})
        self.assertEqual(fed, [outputs[1]])
        self.assertIn("error", _dispatch(comp, "connect", {**params, "output_name": "Depth"}))
        _dispatch(comp, "connect", params)
        self.assertEqual(fed, [outputs[1], source])


    def test_a_keyframe_fusion_did_not_make_is_not_a_success(self):
        class Elsewhere(_Input):
            def __setitem__(self, time, value):
                self.spline.keys[0.0] = value
        result = _keyframe(_Tool(Elsewhere(spline_cls=_Spline), 0), 10, 5.0)
        self.assertFalse(result.get("success"), result)
        self.assertIs(_keyframe(_Tool(_Input(), 0), 10, 5.0)["verified"], True)


class PublishTest(OnFakeResolve):
    """Writing what an analysis found into a clip's metadata."""

    def publish(self, proposed):
        clip = self.resolve.project.root.add_clip("A.mov", "/a.mov", uid="clip-1")
        self.resolve.answer("MediaPoolItem.GetThirdPartyMetadata", "")
        record = {"clip_id": "clip-1", "clip_name": "A.mov"}
        params = {"confirm": True, "dry_run": False, "fields": list(proposed), "include_provenance": False,
                  "_pre_resolved_reports": {"clip-1": {"clip": {"clip_id": "clip-1"}}}}
        with mock.patch.object(server, "_media_analysis_records_from_target", return_value=([record], {}, [], None)), \
                mock.patch.object(server, "_media_analysis_publish_confirmed", return_value=True), \
                mock.patch.object(server, "_media_analysis_timed_marker_decision", return_value={"enabled": False}), \
                mock.patch.object(server, "_media_analysis_metadata_writeback_enabled", return_value=True), \
                mock.patch.object(server, "_media_analysis_capabilities_for_request", return_value={}), \
                mock.patch.object(server, "_media_analysis_report_metadata_candidates",
                                  return_value={"fields": proposed}):
            return asyncio.run(server._publish_clip_metadata_from_analysis(self.resolve.project, params, None)), clip

    def test_only_fields_that_landed_are_named_as_written(self):
        self.resolve.accept_only("MediaPoolItem.SetMetadata", times=1)
        result, clip = self.publish({"Description": "a dog", "Comments": "good"})
        row = result["results"][0]
        self.assertFalse(row["success"])
        self.assertEqual(row["fields_written"], list(clip.metadata))
        self.assertEqual(len(row["fields_written"]), 1)
        self.assertEqual(len(row["write_errors"]), 1)

    def test_a_publish_that_landed_names_every_field(self):
        result, clip = self.publish({"Description": "a dog", "Comments": "good"})
        self.assertTrue(result["results"][0]["success"], result)
        self.assertEqual(result["results"][0]["fields_written"], ["Description", "Comments"])
        self.assertEqual(result["changed_clip_count"], 1)
        self.assertIn("good", clip.metadata["Comments"])


class ExtensionTest(unittest.TestCase):
    def test_lua_that_was_not_checked_is_not_called_valid(self):
        with mock.patch.object(server, "_find_luac", return_value=None):
            result = server._validate_lua_syntax("x = = 1")
        self.assertIsNone(result["valid"])
        self.assertIn("Not checked", result["note"])

    def test_a_preview_refuses_what_the_install_would_refuse(self):
        bad = {"extension_type": "script", "name": "_mcp_x", "language": "python", "dry_run": True,
               "source": f"{server._SCRIPT_MARKER}\ndef broken(:\n"}
        self.assertIn("error", server._safe_install_extension(bad))
        good = {**bad, "source": f"# {server._SCRIPT_MARKER}\nprint(1)\n"}
        result = server._safe_install_extension(good)
        self.assertTrue(result.get("would_install"), result)
        aces = server._safe_install_extension({"extension_type": "dctl", "name": "_mcp_x", "dry_run": True,
                                               "category": "aces_odt", "source": f"// {server._DCTL_MARKER}\n"})
        self.assertEqual(aces["lifecycle"], server._refresh_or_restart_required(
            {"extension_type": "dctl", "category": "aces_odt"}))


class CorrectionsTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(timeline_brain_db.close_all)  # Windows does not delete an open database
        self.root = folder.name
        self.clip_dir = os.path.join(self.root, "clips", "one")
        os.makedirs(self.clip_dir)
        with open(os.path.join(self.clip_dir, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump({"clip": {"clip_id": "clip-1"}}, handle)

    def update(self, **params):
        return server._v2_update_field(self.root, {"field_path": "visual.shot_size", "new_value": "CU", **params},
                                       entity_type="clip")

    def test_a_folder_that_is_missing_or_another_clips_is_refused(self):
        self.assertEqual(self.update(clip_id="clip-1", clip_dir="two")["error"]["code"], "CLIP_DIR_NOT_FOUND")
        self.assertFalse(os.path.exists(os.path.join(self.root, "clips", "two")))
        self.assertEqual(self.update(clip_id="clip-9", clip_dir="one")["error"]["code"], "CLIP_DIR_MISMATCH")

    def test_corrections_are_listed_by_folder(self):
        self.assertNotIn("error", self.update(clip_id="clip-1", clip_dir="one"))
        listed = server._v2_list_corrections(self.root, {"clip_dir": "one"})
        self.assertEqual(listed["clip_id"], "clip-1")
        self.assertEqual(listed["current_field_count"], 1)

    def test_recent_reports_reads_the_registry_in_use(self):
        base = os.path.join(self.root, "analysis")
        os.makedirs(base)
        rows = [{"clip_id": f"c{index}", "signature_hash": "h", "analyzed_at": f"2026-01-0{index}T00:00:00Z",
                 "analysis_json": f"/r{index}"} for index in (1, 2)]
        with open(os.path.join(base, media_analysis.ANALYSIS_REGISTRY_FILENAME), "w", encoding="utf-8") as handle:
            json.dump({"entries": rows, "version": 1}, handle)
        with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT": base}), \
                mock.patch.object(server, "_media_analysis_effective_preferences", return_value={}):
            found = server._resource_recent_reports()
        self.assertEqual([row["clip_id"] for row in found["entries"]], ["c2", "c1"])
        self.assertEqual(found["entries"][0]["report_path"], "/r2")


class ColourTest(unittest.TestCase):
    def match(self, **params):
        hero, target = _TimelineItemStub("hero"), _TimelineItemStub("t1")
        project = _ProjectStub()
        timeline = _TimelineStub({1: [hero, target]})
        with mock.patch.object(server, "_grade_evidence_base", side_effect=self.evidence), \
                mock.patch.object(server, "_get_tl", return_value=(project, timeline, None)):
            result = server._bulk_match_to_hero(project, {
                "hero_id": "hero", "target_ids": ["t1"], "method": "copy_grade",
                "dry_run": False, **params})
        return result, hero

    @staticmethod
    def evidence(_project, _item, params):
        coverage = {"min_source_trust": params.get("min_source_trust"),
                    "clips": [{"source_trust": "low", "below_min_source_trust": True}]}
        return {"structured": {"coverage": coverage if params.get("include_coverage") else {}}, "warnings": []}

    def test_a_hero_below_the_asked_trust_gets_no_token(self):
        result, hero = self.match(min_source_trust="high")
        self.assertFalse(result.get("success"), result)
        self.assertNotIn("confirm_token", result)
        self.assertEqual(hero.copy_grades_calls, [])

    def test_without_the_gate_a_token_is_issued(self):
        result, _ = self.match()
        self.assertIn("confirm_token", result)

    def test_actions_that_need_no_clip_work_on_an_empty_track(self):
        fake = FakeResolve()
        fake.answer("Project.GetColorGroupsList", [])
        with mock.patch.object(server, "get_resolve", return_value=fake):
            result = server.timeline_item_color("color_group_capabilities", {})
        self.assertNotIn("error", result)


class GrabTest(OnFakeResolve):
    def grab(self, **extra):
        gallery = self.resolve.project.gallery
        if len(gallery.albums) == 1:
            gallery.CreateGalleryStillAlbum()
        into = []
        real = self.resolve.timeline.GrabStill
        self.resolve.timeline.GrabStill = lambda: into.append(gallery.current.name) or real()
        with mock.patch.object(server, "_playback_refusal", return_value=None):
            result = server.gallery_stills("grab_and_export", {"folder_path": os.path.join(self.tmp, "s"), **extra})
        return result, into, gallery.current.name

    def test_a_named_album_is_the_one_grabbed_into(self):
        with mock.patch.object(server, "_resolve_safe_dir", side_effect=lambda path: path):
            _, into, after = self.grab(album_index=1)
            self.assertEqual((into, after), (["Stills 2"], "Stills 1"))
            self.resolve.accept_only("Gallery.SetCurrentStillAlbum")
            result, into, _ = self.grab(album_index=1)
        self.assertIn("error", result)
        self.assertEqual(into, [])

    def test_without_an_album_the_current_one_is_used(self):
        with mock.patch.object(server, "_resolve_safe_dir", side_effect=lambda path: path):
            _, into, after = self.grab()
        self.assertEqual((into, after), (["Stills 1"], "Stills 1"))


class PathsTest(unittest.TestCase):
    def test_temp_paths_written_another_way_are_redirected(self):
        for system, path in (("Darwin", "/Users/../tmp/x"), ("Darwin", "/private//tmp/x"), ("Linux", "/home/../tmp/x")):
            with mock.patch("platform.system", return_value=system):
                self.assertTrue(server._resolve_safe_dir(path).endswith("resolve-stills"), path)
        with mock.patch("platform.system", return_value="Linux"):
            self.assertEqual(server._resolve_safe_dir("/home/sam/../sam/stills"), "/home/sam/../sam/stills")

    def test_the_windows_temp_folder_is_matched_in_any_case(self):
        import ntpath
        fake_os = SimpleNamespace(path=SimpleNamespace(
            **{name: getattr(ntpath, name) for name in ("normcase", "commonpath", "join")},
            abspath=ntpath.normpath, expanduser=lambda path: r"C:\Users\Sam"))
        with mock.patch("platform.system", return_value="Windows"), mock.patch.object(server, "os", fake_os), \
                mock.patch.object(server.tempfile, "gettempdir", return_value=r"C:\Users\Sam\AppData\Local\Temp"):
            self.assertTrue(server._resolve_safe_dir(r"c:\users\sam\appdata\local\temp\x").endswith("resolve-stills"))
            self.assertEqual(server._resolve_safe_dir(r"D:\stills"), r"D:\stills")

    def test_the_log_is_written_as_utf8(self):
        with mock.patch.object(server, "_log_file_from_env", return_value="x.log"), \
                mock.patch.object(server.logging, "FileHandler") as handler:
            server._log_handlers()
        self.assertEqual(handler.call_args.kwargs.get("encoding"), "utf-8")


class AudioTest(OnFakeResolve):
    def test_a_probe_says_what_it_left_changed(self):
        timeline = self.resolve.timeline
        item = timeline.add_item("A", 86400, 48, uid="item-1", clip=self.resolve.project.root.add_clip("A", "/a.mov"))
        item.properties["AudioSyncOffset"] = 0
        params = {"timeline_item_id": "item-1", "properties": {"AudioSyncOffset": 5}}
        with mock.patch.object(server, "_audio_item_from_params", return_value=(item, None)):
            good = server._safe_set_audio_properties(timeline, params)
            self.assertEqual((good["success"], good["verified"], item.properties["AudioSyncOffset"]), (True, True, 0))
            real, calls = item.SetProperty, []
            item.SetProperty = lambda key, value: calls.append(value) or (real(key, value) if len(calls) == 1 else True)
            left = server._safe_set_audio_properties(timeline, params)
            self.assertFalse(left["success"])
            self.assertEqual(left["not_restored"], {"AudioSyncOffset": 0})

    def test_a_value_that_cannot_be_read_is_not_written_over(self):
        item = SimpleNamespace(GetProperty=lambda key: None, SetProperty=mock.Mock(return_value=True))
        with mock.patch.object(server, "_audio_item_from_params", return_value=(item, None)):
            result = server._safe_set_audio_properties(None, {"properties": {"AudioSyncOffset": 5}})
            self.assertFalse(result["success"])
            item.SetProperty.assert_not_called()
            server._safe_set_audio_properties(None, {"properties": {"AudioSyncOffset": 5}, "restore": False})
            item.SetProperty.assert_called_once()


class KeyframeProbeTest(unittest.TestCase):
    def probe(self, answers, capture=None):
        values = {"ZoomX": 1.0}

        def write(key, value):
            took = answers.pop(0)
            if took:
                values[key] = value
            return took
        item = SimpleNamespace(GetStart=lambda: 0, GetEnd=lambda: 10, GetProperty=values.get, SetProperty=write)
        shots = capture or (lambda *args: SimpleNamespace(data=b"same"))
        with mock.patch.object(server, "_playhead_frame_export", side_effect=shots), \
                mock.patch.object(server, "_playback_refusal", return_value=None):
            return server._timeline_item_probe_keyframe_override(None, None, item, {})

    def test_a_refused_nudge_is_not_called_a_keyframe(self):
        result = self.probe([False, True, True])
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertIn("refused", str(result))

    def test_a_failed_capture_still_reports_a_property_left_changed(self):
        seen = []

        def third_fails(*args):
            seen.append(1)
            return server._err("no frame") if len(seen) == 3 else SimpleNamespace(data=b"x")
        result = self.probe([True, False, False], third_fails)
        self.assertIn("error", result)
        self.assertIn("ZoomX", json.dumps(result, default=str))


class ScalingTest(unittest.TestCase):
    def test_the_projects_scaling_mode_is_read_by_its_real_name(self):
        settings = {"timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080",
                    "timelineInputResMismatchBehavior": "centerCrop"}
        timeline = SimpleNamespace(GetSetting=lambda key: settings.get(key, ""))
        clip = SimpleNamespace(GetClipProperty=lambda key: "3840x2160")
        item = SimpleNamespace(GetProperty=lambda key: 0, GetMediaPoolItem=lambda: clip)
        _, err = server._edit_transform_pixel_units(timeline, item, {})
        self.assertEqual(err["error"]["code"], "SCALING_MODE_UNMEASURED")
        settings["timelineInputResMismatchBehavior"] = "scaleToFit"
        self.assertIsNone(server._edit_transform_pixel_units(timeline, item, {})[1])


if __name__ == "__main__":
    unittest.main()
