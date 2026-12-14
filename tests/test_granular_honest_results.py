"""No granular tool may say "success" on Resolve's word alone.

Every tool that writes runs on a Resolve that answers True to every write and changes nothing.
What the tool answers must be a failure, or a success that says it could not be checked. The
compound server has the same test in test_honest_results.py.
"""
import ast
import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from src.granular import common
from src.utils.verified_write import READBACKS
from tests import stub_resolve
from tests.test_granular_every_tool import EXAMPLES, ITEM, REFUSES, OnStubResolve

GRANULAR = Path(__file__).resolve().parent.parent / "src" / "granular"

#: Values the stand-in does not already report, so a write that changed nothing can be seen to.
DIFFERENT = {
    "set_clip_color": {"clip_id": "clip-1", "color": "Teal"},
    "ti_set_clip_color": {"color": "Teal"},
    "add_clip_flag": {"clip_id": "clip-1", "color": "Green"},
    "ti_add_flag": {"color": "Green"},
    "graph_set_node_cache_mode": {"node_index": 1, "cache_value": 0},
    "set_current_render_format_and_codec": {"format_name": "mov", "codec_name": "ProRes"},
    "set_current_render_mode": {"mode": 0},
    "set_keyframe_mode": {"mode": 2},
    "set_selected_clip": {"clip_id": "clip-2"},
    "set_still_label": {"album_index": 0, "still_index": 0, "label": "Other"},
    "set_timeline_item_use_timeline_for_output_blanking": {"use_timeline": False},
    "ti_load_version": {"version_name": "Version 2"},
    "ti_select_take": {"take_index": 2},
    "ti_set_color_output_cache": {"enabled": False},
    **{name: {"preset_name": "text"} for name in (
        "delete_burn_in_preset", "delete_layout_preset_tool", "delete_user_preferences_preset")},
}

_OBJECT = "answers with the name or id read from the object Resolve returned"
_FILE = "judged by the file on disk"
_OPEN_PROJECT = "judged by the project that is open afterwards (utils/project_switch.py)"
_HERE = "the stand-in has one, and it is the current one already"

#: Tools whose plain success rests on something else than a readback, and what that is.
OTHER_EVIDENCE = {
    **dict.fromkeys((
        "add_items_to_media_pool_from_storage", "add_render_job", "add_subfolder", "add_timeline_item_transition",
        "append_to_timeline", "create_multicam_clip", "create_timeline", "create_timeline_from_clips",
        "folder_remove_motion_blur", "generate_speech", "import_media", "import_timeline_from_file",
        "remove_clip_motion_blur", "timeline_create_compound_clip", "timeline_duplicate"), _OBJECT),
    **dict.fromkeys(("archive_project", "attenuate_lut_file", "install_lut_file", "remove_lut_file",
                     "render_with_quick_export"), _FILE),
    **dict.fromkeys(("create_cloud_project_tool", "import_cloud_project_tool", "import_project_from_file",
                     "load_cloud_project", "load_cloud_project_tool", "restore_cloud_project_tool",
                     "restore_project"), _OPEN_PROJECT),
    "set_current_database": "judged by the database that is open afterwards",
    "quit_resolve": "judged by the process; the stand-in skips it",
    "stop_rendering": "judged by IsRenderingInProgress",
    "set_current_still_album": _HERE,
    "ti_assign_to_color_group": _HERE,
    "graph_apply_grade_from_drx": "says in `verification` and `warning` that no graph changed",
    "timeline_create_subtitles_from_audio": "says verified: false, with the track count before and after",
}


def _is_write(kind, name):
    returns = stub_resolve.stub_classes()[0].get(kind, ({}, ()))[0].get(name, (None, None))[1]
    return not name.startswith(("Get", "Is")) and getattr(returns, "id", None) == "bool"


def _plain_success(answer):
    """Does this answer say "done" without saying whether it was checked?"""
    if isinstance(answer, str):
        return answer.startswith("Success") and "could not be checked" not in answer
    if not isinstance(answer, dict) or not answer.get("success"):
        return False
    return not (answer.get("verified") is None and answer.get("unverified"))


class AcceptsEverythingTest(OnStubResolve):
    maxDiff = None

    def setUp(self):
        super().setUp()
        real = stub_resolve.StubObject.__getattr__

        def accept_only(obj, name):
            found = real(obj, name)
            if not callable(found) or not _is_write(obj.kind, name):
                return found
            return lambda *args: obj.world.calls.append((f"{obj.kind}.{name}", args)) or True
        self._patch(stub_resolve.StubObject, "__getattr__", accept_only)

    def test_no_tool_gives_a_plain_success(self):
        wrong = []
        for name, tool in sorted(common.mcp._tool_manager._tools.items()):
            if tool.annotations.readOnlyHint:
                continue
            with contextlib.redirect_stdout(io.StringIO()):
                self.doCleanups()
                self.setUp()
                answer = self.call(name, DIFFERENT.get(name) or EXAMPLES.get(name))
            self.assertNotIn("CRASHED", str(answer), name)
            if _plain_success(answer) and name not in OTHER_EVIDENCE:
                wrong.append(f"{name}: {str(answer)[:200]}")
        self.assertEqual(wrong, [], f"{len(wrong)} tools\n" + "\n".join(wrong))


class RealChangesTest(OnStubResolve):
    """The other side: what Resolve did do still reads as done."""

    def test_a_change_that_landed_is_verified(self):
        for name, arguments in (
                ("timeline_set_name", {"name": "Cut A v2"}),
                ("timeline_add_track", {"track_type": "audio"}),
                ("timeline_set_current_timecode", {"timecode": "01:00:02:00"}),
                ("set_clip_property", {"clip_id": "clip-1", "property_name": "Comments", "property_value": "ok"}),
                ("set_current_media_pool_folder", {"folder_path": "Master/Day 1"}),
                ("ti_set_property", {"property_name": "Pan", "property_value": 5.0})):
            with self.subTest(tool=name):
                answer = self.call(name, arguments)
                self.assertIs(answer["success"], True, answer)
                self.assertIs(answer["verified"], True, answer)
                self.assertNotIn("error", answer)

    def test_a_sentence_for_a_change_that_landed_says_only_that(self):
        for name, arguments, sentence in (
                ("set_project_setting", {"setting_name": "timelineFrameRate", "setting_value": "25"},
                 "Successfully set project setting 'timelineFrameRate' to numeric value 25"),
                ("set_timeline_format_tool", {"width": 3840, "height": 2160, "frame_rate": 25},
                 "Successfully set timeline format to 3840x2160 at 25.0 fps (progressive)"),
                ("set_timeline_item_composite", {"timeline_item_id": ITEM, "opacity": 0.5},
                 "Successfully set opacity to 0.5 for timeline item 'A001.mov'"),
                ("switch_page", {"page": "color"}, "Successfully switched to color page")):
            with self.subTest(tool=name):
                self.assertEqual(self.call(name, arguments), sentence)

    def test_a_refusal_is_still_a_refusal(self):
        self.world.current.answers["SetName"] = False
        self.assertEqual({key: value for key, value in self.call("timeline_set_name", {"name": "X"}).items()
                          if key in ("success", "name", "verified", "error")}, {"success": False, "name": "X"})

    def test_an_aaf_resolve_did_not_write_is_not_exported(self):
        arguments = {"file_path": "{tmp}/out.aaf", "export_type": "EXPORT_AAF"}
        self.assertTrue(self.call("timeline_export", arguments)["success"])
        self.world.current.answers["Export"] = True
        self.assertFalse(self.call("timeline_export", {**arguments, "file_path": "{tmp}/two.aaf"})["success"])


class KeyframeTest(unittest.TestCase):
    """No typed stub has the keyframe calls, so these run on an item of their own."""

    def setUp(self):
        self.frames, self.accepts_only = {10: 1.0}, ()
        item = mock.Mock()
        item.GetUniqueId.return_value, item.GetType.return_value = ITEM, "Video"
        item.GetStart.return_value, item.GetEnd.return_value = 0, 100
        item.GetKeyframeCount.side_effect = lambda prop: len(self.frames)
        item.GetKeyframeAtIndex.side_effect = lambda prop, index: {"frame": sorted(self.frames)[index]}
        item.GetPropertyAtKeyframeIndex.side_effect = lambda prop, index: self.frames[sorted(self.frames)[index]]

        def add(prop, frame, value, *_):
            if "AddKeyframe" not in self.accepts_only:
                self.frames[frame] = value
            return True

        def delete(prop, frame):
            if "DeleteKeyframe" not in self.accepts_only:
                self.frames.pop(frame, None)
            return True
        item.AddKeyframe.side_effect, item.DeleteKeyframe.side_effect = add, delete
        timeline = mock.Mock()
        timeline.GetTrackCount.side_effect = lambda kind: int(kind == "video")
        timeline.GetItemListInTrack.return_value = [item]
        project = mock.Mock()
        project.GetCurrentTimeline.return_value = timeline
        from src.granular import timeline_item
        for name, value in (("get_current_project", lambda: (mock.Mock(), project)),
                            ("_requires_method", lambda *args: None)):
            patcher = mock.patch.object(timeline_item, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tools = timeline_item

    def _move(self):
        return self.tools.modify_keyframe(ITEM, "Pan", 10, new_frame=20)

    def test_a_keyframe_that_moved(self):
        self.assertEqual(self._move(), "Successfully moved keyframe for Pan from frame 10 to frame 20")
        self.assertEqual(self.frames, {20: 1.0})

    def test_one_that_was_not_deleted_is_not_moved(self):
        self.accepts_only = ("DeleteKeyframe",)
        self.assertIn("nothing was moved", self._move())
        self.assertEqual(self.frames, {10: 1.0})
        self.assertIn("reading it back shows no change", self.tools.delete_keyframe(ITEM, "Pan", 10))

    def test_one_that_was_deleted_and_not_added_says_so(self):
        self.accepts_only = ("AddKeyframe",)
        answer = self._move()
        self.assertTrue(answer.startswith("Error"), answer)
        self.assertIn("the one at frame 10 was deleted and none was added", answer)

    def test_a_value_and_an_interpolation_are_not_claimed(self):
        for answer in (self.tools.modify_keyframe(ITEM, "Pan", 10, new_value=2.0),
                       self.tools.set_keyframe_interpolation(ITEM, "Pan", 10, "Bezier")):
            self.assertTrue(answer.startswith("Successfully"), answer)
            self.assertIn("could not be checked", answer)


#: Writes a granular tool makes without `_write`, and how their answer is made honest.
DIRECT = {
    "AddTrack": "media_pool._ensure_timeline_tracks_for_multicam counts the tracks after each one",
    "SetCurrentTimecode": "the playhead is read back beside the call",
    **dict.fromkeys(("CreateMagicMask", "DisableBackgroundTasksForCurrentResolveSession", "GrabAllStills",
                     "AddTimelineMattesToMediaPool"), "the answer goes through _unread"),
    "ArchiveProject": OTHER_EVIDENCE["archive_project"],
    **dict.fromkeys(("ImportProject", "RestoreProject"), _OPEN_PROJECT),
    **dict.fromkeys(("PerformAudioClassification", "ClearAudioClassification", "AnalyzeForIntellisearch"),
                    "the answer goes through _ai_result_payload, which adds the reason"),
}


def _direct_writes(source):
    """Resolve writes in this source that are not made through the shared helper."""
    writes = {name for kind in stub_resolve.stub_classes()[0] for name in stub_resolve.stub_classes()[0][kind][0]
              if _is_write(kind, name)} | set(READBACKS)
    return [(node.lineno, node.func.attr) for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in writes and not node.func.attr.startswith("Export")]


class SourceGuardTest(unittest.TestCase):
    def test_every_write_goes_through_the_helper(self):
        found, used = [], set()
        for path in sorted(GRANULAR.glob("*.py")):
            for line, method in _direct_writes(path.read_text(encoding="utf-8")):
                used.add(method)
                if method not in DIRECT:
                    found.append(f"{path.name}:{line} {method}")
        self.assertEqual(found, [], "call it with _write (src/granular/common.py)")
        self.assertEqual(sorted(set(DIRECT) - used), [], "these no longer need an exception")

    def test_the_guard_sees_the_old_shapes(self):
        for source in ('def f(x):\n    return {"success": bool(x.SetName("a"))}',
                       'def f(x):\n    result = x.SetLUT(1, "a")\n    return {"success": bool(result)}'):
            self.assertEqual(len(_direct_writes(source)), 1)
        self.assertEqual(_direct_writes('def f(x):\n    return _write(x, "SetName", "a")'), [])


if __name__ == "__main__":
    unittest.main()
