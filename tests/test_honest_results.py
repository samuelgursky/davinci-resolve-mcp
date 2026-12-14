"""An action says a change was made and checked only when Resolve was read back and shows it.

The main case is a Resolve that answers True to every write and changes nothing. Whatever the
server says about it, it must not say "verified".
"""
import ast
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src import server
from src.utils import verified_write
from src.utils.verified_write import READBACKS
from tests.fake_resolve import FakeResolve, api_listing

SERVER = Path(__file__).resolve().parent.parent / "src" / "server.py"

# What the fake does not model: fixed answers, so a write that changed nothing can be seen to.
FIXED = {
    "MediaPoolItem.GetFlagList": ["Red"], "TimelineItem.GetFlagList": ["Red"],
    "MediaPool.GetSelectedClips": [],
    "MediaPoolItem.GetThirdPartyMetadata": "", "MediaPool.GetClipMatteList": ["/m.mov"],
    "Project.GetColorGroupsList": None, "Project.GetRenderPresetList": ["Web"],
    "ProjectManager.GetFolderListInCurrentFolder": ["Ads"],
    "Resolve.GetKeyframeMode": 0.0, "Resolve.GetLayoutPresetList": ["Mine"],
    "Resolve.GetBurnInPresetList": ["Mine"], "Resolve.GetUserPreferencesPresetList": ["Mine"],
    "Timeline.GetOutputBlanking": {"Top": 0.0}, "TimelineItem.GetOutputBlanking": {"Top": 0.0},
    "Timeline.GetVoiceIsolationState": {"isEnabled": False, "amount": 0},
    "TimelineItem.GetVoiceIsolationState": {"isEnabled": False, "amount": 0},
    "TimelineItem.GetUseTimelineForOutputBlanking": False, "TimelineItem.GetSpeed": {"Percentage": 100.0},
    "TimelineItem.GetFades": {"FadeIn": 0}, "TimelineItem.GetFusionCompNameList": ["Comp 1"],
    "TimelineItem.GetFusionCompCount": 1, "TimelineItem.GetIsFusionOutputCacheEnabled": False,
    "TimelineItem.GetIsColorOutputCacheEnabled": False, "TimelineItem.GetTakesCount": 2,
    "TimelineItem.GetSelectedTakeIndex": 1, "Graph.GetNodeCacheMode": -1, "Graph.GetNumNodes": 2,
}

#: (tool, action, parameters). One call for every write the server makes through `_write`.
ITEM, CLIP, SUB = {"track_type": "video", "track_index": 1, "item_index": 0}, "pool-1", "bin-1"
CALLS = [
    ("resolve_control", "open_page", {"page": "media"}),
    ("resolve_control", "set_keyframe_mode", {"mode": 1}),
    ("resolve_control", "save_user_preferences_preset", {"name": "New"}),
    ("resolve_control", "load_user_preferences_preset", {"name": "Mine"}),
    ("resolve_control", "delete_user_preferences_preset", {"name": "Mine"}),
    ("layout_presets", "save", {"name": "New"}),
    ("layout_presets", "load", {"name": "Mine"}),
    ("layout_presets", "update", {"name": "Mine"}),
    ("layout_presets", "import_preset", {"path": "{tmp}/in.txt"}),
    ("layout_presets", "delete", {"name": "Mine"}),
    ("render_presets", "import_render", {"path": "{tmp}/in.txt"}),
    ("render_presets", "import_burnin", {"path": "{tmp}/in.txt"}),
    ("render_presets", "delete_burnin", {"name": "Mine"}),
    ("project_manager_folders", "create", {"name": "New"}),
    ("project_manager_folders", "delete", {"name": "Ads"}),
    ("project_settings", "set_name", {"name": "New"}),
    ("project_settings", "set_setting", {"name": "timelineFrameRate", "value": "25"}),
    ("project_settings", "set_preset", {"name": "HD"}),
    ("project_settings", "refresh_luts", {}),
    ("project_settings", "load_burnin_preset", {"name": "Mine"}),
    ("project_settings", "insert_audio", {"media_path": "{tmp}/in.txt"}),
    ("project_settings", "apply_fairlight_preset", {"preset_name": "Mix"}),
    ("project_settings", "delete_color_group", {"name": "Night"}),
    ("render", "delete_job", {"job_id": "RenderJob-1"}),
    ("render", "delete_all_jobs", {}),
    ("render", "set_mode", {"mode": 0}),
    ("render", "set_settings", {"settings": {"CustomName": "x"}}),
    ("render", "load_preset", {"name": "Web"}),
    ("render", "save_preset", {"name": "New"}),
    ("render", "delete_preset", {"name": "Web"}),
    ("media_storage", "reveal", {"path": "{tmp}/in.txt"}),
    ("media_storage", "add_clip_mattes", {"clip_id": CLIP, "paths": ["{tmp}/in.txt"]}),
    ("media_pool", "set_current_folder", {"path": "Master/Day 1"}),
    ("media_pool", "delete_folders", {"folder_ids": [SUB]}),
    ("media_pool", "move_folders", {"folder_ids": [SUB], "target_path": "Master/Day 2"}),
    ("media_pool", "refresh", {}),
    ("media_pool", "delete_clips", {"clip_ids": [CLIP]}),
    ("media_pool", "delete_timelines", {"timeline_ids": ["tl-b"]}),
    ("media_pool", "move_clips", {"clip_ids": [CLIP], "target_path": "Master/Day 1"}),
    ("media_pool", "relink", {"clip_ids": [CLIP], "folder_path": "{tmp}"}),
    ("media_pool", "unlink", {"clip_ids": [CLIP]}),
    ("media_pool", "auto_sync_audio", {"clip_ids": [CLIP, "pool-2"]}),
    ("media_pool", "set_selected", {"clip_id": CLIP}),
    ("media_pool", "delete_clip_mattes", {"clip_id": CLIP, "paths": ["/m.mov"]}),
    ("media_pool", "import_folder", {"path": "{tmp}/in.txt"}),
    ("folder", "transcribe_audio", {}),
    ("folder", "clear_transcription", {}),
    ("media_pool_item", "set_name", {"clip_id": CLIP, "name": "New"}),
    ("media_pool_item", "link_full_resolution_media", {"clip_id": CLIP, "path": "{tmp}/in.txt"}),
    ("media_pool_item", "monitor_growing_file", {"clip_id": CLIP}),
    ("media_pool_item", "replace_clip_preserve_sub_clip", {"clip_id": CLIP, "path": "{tmp}/in.txt"}),
    ("media_pool_item", "set_metadata", {"clip_id": CLIP, "key": "Scene", "value": "2"}),
    ("media_pool_item", "set_metadata", {"clip_id": CLIP, "metadata": {"Scene": "2"}}),
    ("media_pool_item", "set_third_party_metadata", {"clip_id": CLIP, "key": "Roll", "value": "2"}),
    ("media_pool_item", "set_clip_property", {"clip_id": CLIP, "key": "Comments", "value": "ok"}),
    ("media_pool_item", "set_clip_color", {"clip_id": CLIP, "color": "Teal"}),
    ("media_pool_item", "clear_clip_color", {"clip_id": CLIP}),
    ("media_pool_item", "link_proxy", {"clip_id": CLIP, "proxy_path": "{tmp}/in.txt"}),
    ("media_pool_item", "unlink_proxy", {"clip_id": CLIP}),
    ("media_pool_item", "replace_clip", {"clip_id": CLIP, "path": "{tmp}/in.txt"}),
    ("media_pool_item", "transcribe_audio", {"clip_id": CLIP}),
    ("media_pool_item", "clear_transcription", {"clip_id": CLIP}),
    ("media_pool_item", "set_mark_in_out", {"clip_id": CLIP, "mark_in": 2, "mark_out": 9}),
    ("media_pool_item", "clear_mark_in_out", {"clip_id": CLIP}),
    ("media_pool_item_markers", "add", {"clip_id": CLIP, "frame": 30, "color": "Red", "name": "x"}),
    ("media_pool_item_markers", "update_custom_data", {"clip_id": CLIP, "frame": 3, "custom_data": "new"}),
    ("media_pool_item_markers", "delete_by_color", {"clip_id": CLIP, "color": "Blue"}),
    ("media_pool_item_markers", "delete_at_frame", {"clip_id": CLIP, "frame": 3}),
    ("media_pool_item_markers", "delete_by_custom_data", {"clip_id": CLIP, "custom_data": "tag"}),
    ("media_pool_item_markers", "add_flag", {"clip_id": CLIP, "color": "Green"}),
    ("media_pool_item_markers", "clear_flags", {"clip_id": CLIP, "color": "Red"}),
    ("timeline", "set_current", {"index": 2}),
    ("timeline", "set_name", {"name": "New"}),
    ("timeline", "set_output_blanking", {"options": {"Top": 10.0}}),
    ("timeline", "set_start_timecode", {"timecode": "02:00:00:00"}),
    ("timeline", "add_track", {"track_type": "video"}),
    ("timeline", "delete_track", {"track_type": "video", "index": 2}),
    ("timeline", "set_track_enable", {"track_type": "video", "index": 1, "enabled": False}),
    ("timeline", "set_track_lock", {"track_type": "video", "index": 1, "locked": True}),
    ("timeline", "set_track_name", {"track_type": "video", "index": 1, "name": "New"}),
    ("timeline", "delete_clips", {"clip_ids": ["item-1"]}),
    ("timeline", "set_clips_linked", {"clip_ids": ["item-1", "item-2"], "linked": True}),
    ("timeline", "import_into_timeline", {"path": "{tmp}/in.txt"}),
    ("timeline", "set_setting", {"name": "timelineFrameRate", "value": "25"}),
    ("timeline", "set_mark_in_out", {"mark_in": 2, "mark_out": 9}),
    ("timeline", "clear_mark_in_out", {}),
    ("timeline", "convert_to_stereo", {}),
    ("timeline", "set_voice_isolation_state", {"track_index": 1, "state": {"isEnabled": True, "amount": 50}}),
    ("timeline", "bulk_set_item_properties", {"ops": [
        {"timeline_item_id": "item-1", "properties": {"Pan": 5.0}, "enabled": False, "clip_color": "Teal"}]}),
    ("timeline", "set_title_text", {"timeline_item_id": "item-1", "text": "Hello", "property_key": "Text"}),
    ("timeline_markers", "add", {"frame": 86450, "color": "Red", "name": "x"}),
    ("timeline_markers", "update_custom_data", {"frame": 3, "custom_data": "new"}),
    ("timeline_markers", "delete_by_color", {"color": "Blue"}),
    ("timeline_markers", "delete_at_frame", {"frame": 3}),
    ("timeline_markers", "delete_by_custom_data", {"custom_data": "tag"}),
    ("timeline_ai", "detect_scene_cuts", {}),
    ("timeline_ai", "analyze_dolby_vision", {}),
    ("timeline_item", "flatten_multicam", ITEM),
    ("timeline_item", "set_output_blanking", {**ITEM, "options": {"Top": 10.0}}),
    ("timeline_item", "set_use_timeline_for_output_blanking", {**ITEM, "use_timeline": True}),
    ("timeline_item", "set_speed", {**ITEM, "options": {"Percentage": 50.0}}),
    ("timeline_item", "set_fades", {**ITEM, "options": {"FadeIn": 5}}),
    ("timeline_item", "set_property", {**ITEM, "key": "Pan", "value": 5.0}),
    ("timeline_item", "set_transform", {**ITEM, "Pan": 5.0, "Tilt": 2.0}),
    ("timeline_item", "set_crop", {**ITEM, "CropLeft": 5.0}),
    ("timeline_item", "set_composite", {**ITEM, "Opacity": 50.0}),
    ("timeline_item", "set_audio", {**ITEM, "Volume": 2.0}),
    ("timeline_item", "set_retime", {**ITEM, "process": 2}),
    ("timeline_item", "set_clip_enabled", {**ITEM, "enabled": False}),
    ("timeline_item", "update_sidecar", ITEM),
    ("timeline_item", "load_burnin_preset", {**ITEM, "name": "Mine"}),
    ("timeline_item", "set_name", {**ITEM, "name": "New"}),
    ("timeline_item", "set_voice_isolation_state", {**ITEM, "state": {"isEnabled": True, "amount": 50}}),
    ("timeline_item", "add_keyframe", {**ITEM, "property": "Pan", "frame": 9, "value": 1.0}),
    ("timeline_item", "modify_keyframe", {**ITEM, "property": "Pan", "frame": 5, "value": 1.0}),
    ("timeline_item", "delete_keyframe", {**ITEM, "property": "Pan", "frame": 5}),
    ("timeline_item", "set_keyframe_interpolation",
     {**ITEM, "property": "Pan", "frame": 5, "interpolation": "Linear"}),
    ("timeline_item_markers", "add", {**ITEM, "frame": 30, "color": "Red", "name": "x"}),
    ("timeline_item_markers", "update_custom_data", {**ITEM, "frame": 3, "custom_data": "new"}),
    ("timeline_item_markers", "delete_by_color", {**ITEM, "color": "Blue"}),
    ("timeline_item_markers", "delete_at_frame", {**ITEM, "frame": 3}),
    ("timeline_item_markers", "delete_by_custom_data", {**ITEM, "custom_data": "tag"}),
    ("timeline_item_markers", "add_flag", {**ITEM, "color": "Green"}),
    ("timeline_item_markers", "clear_flags", {**ITEM, "color": "Red"}),
    ("timeline_item_markers", "set_clip_color", {**ITEM, "color": "Teal"}),
    ("timeline_item_markers", "clear_clip_color", ITEM),
    ("timeline_item_fusion", "delete_comp", {**ITEM, "name": "Comp 1"}),
    ("timeline_item_fusion", "rename_comp", {**ITEM, "old_name": "Comp 1", "new_name": "New"}),
    ("timeline_item_fusion", "set_cache", {**ITEM, "value": True}),
    ("timeline_item_color", "set_cdl", {**ITEM, "cdl": {"NodeIndex": "1", "Slope": "1 1 1", "Offset": "0 0 0",
                                                        "Power": "1 1 1", "Saturation": "0.5"}}),
    ("timeline_item_color", "copy_grades", {**ITEM, "target_ids": ["item-2"], "acknowledge_trap": True}),
    ("timeline_item_color", "add_version", {**ITEM, "name": "New"}),
    ("timeline_item_color", "load_version", {**ITEM, "name": "Old"}),
    ("timeline_item_color", "rename_version", {**ITEM, "old_name": "Version 1", "new_name": "New"}),
    ("timeline_item_color", "delete_version", {**ITEM, "name": "Version 1"}),
    ("timeline_item_color", "assign_color_group", {**ITEM, "group_name": "Night"}),
    ("timeline_item_color", "remove_from_color_group", ITEM),
    ("timeline_item_color", "set_color_cache", {**ITEM, "enabled": True}),
    ("timeline_item_color", "set_fusion_cache", {**ITEM, "enabled": True}),
    ("timeline_item_color", "reset_all_node_colors", ITEM),
    ("timeline_item_color", "stabilize", ITEM),
    ("timeline_item_color", "smart_reframe", ITEM),
    ("timeline_item_takes", "add", {**ITEM, "clip_id": CLIP}),
    ("timeline_item_takes", "select", {**ITEM, "index": 2}),
    ("timeline_item_takes", "delete", {**ITEM, "index": 2}),
    ("timeline_item_takes", "finalize", ITEM),
    ("gallery", "set_album_name", {"name": "New"}),
    ("gallery", "set_current_album", {"album_index": 1}),
    ("gallery_stills", "set_label", {"still_index": 0, "label": "New"}),
    ("gallery_stills", "import_stills", {"paths": ["{tmp}/in.txt"]}),
    ("gallery_stills", "delete_stills", {"still_indices": [0]}),
    ("graph", "set_lut", {"node_index": 1, "lut_path": "a.cube", "source": "item"}),
    ("graph", "set_node_cache", {"node_index": 1, "cache_value": 1, "source": "item"}),
    ("graph", "set_node_enabled", {"node_index": 1, "enabled": False, "source": "item"}),
    ("graph", "apply_arri_cdl_lut", {"source": "item"}),
    ("graph", "reset_all_grades", {"source": "item"}),
    ("color_group", "set_name", {"group_name": "Night", "new_name": "New"}),
]

#: Writes with a row in READBACKS that no call above reaches.
NOT_REACHED = {
    "SetInput": "a Fusion call answers nothing at all; tests/test_fusion_node_ops.py and the cases below",
    "SetAttrs": "a Fusion call answers nothing at all; see the cases below",
    # The compound server makes some of these too, outside its shared write helper.
    **dict.fromkeys((
        "AddColorGroup", "AddFusionComp", "AddTimelineMattesToMediaPool", "AnalyzeForIntellisearch",
        "AnalyzeForSlate", "AutoAlignClips", "ClearAudioClassification", "CreateFusionClip",
        "CreateMagicMask", "CreateStereoClip", "DeleteProject",
        "DisableBackgroundTasksForCurrentResolveSession", "GotoParentFolder", "GotoRootFolder",
        "GrabAllStills", "GrabStill", "ImportFusionComp", "ImportUserPreferencesPreset",
        "InsertFusionCompositionIntoTimeline", "InsertFusionGeneratorIntoTimeline",
        "InsertFusionTitleIntoTimeline", "InsertGeneratorIntoTimeline", "InsertOFXGeneratorIntoTimeline",
        "InsertTitleIntoTimeline", "LoadFusionCompByName", "NormalizeAudioLevel", "OpenFolder",
        "PerformAudioClassification", "RegenerateMagicMask", "SaveProject",
        "SetCurrentRenderFormatAndCodec", "SetHighPriority", "StartRendering"),
        "reached through the granular server; see tests/test_granular_honest_results.py"),
}


def _verified_claims(value, where="result"):
    """Every place in an answer that says a change was checked."""
    if isinstance(value, dict):
        for key, inner in value.items():
            if key == "verified" and inner is True:
                yield where
            elif key == "verification" and isinstance(inner, dict) and inner.get("status") == "passed":
                yield f"{where}.verification"
            else:
                yield from _verified_claims(inner, f"{where}.{key}")
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from _verified_claims(inner, f"{where}[{index}]")


class OnFakeResolve(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = folder.name
        with open(os.path.join(self.tmp, "in.txt"), "w", encoding="utf-8") as handle:
            handle.write("x")
        self.resolve = FakeResolve()
        for patcher in (mock.patch.object(server, "get_resolve", lambda: self.resolve),
                        mock.patch.object(server, "resolve", self.resolve),
                        mock.patch.object(server, "_confirm_token_required", return_value=False),
                        mock.patch.object(server._destructive_hook, "_PREFERENCE_PROVIDER", None),
                        mock.patch.object(server._destructive_hook, "_PROVIDER", None),  # no archive copy first
                        mock.patch.object(server._destructive_hook, "STRICT_DEFAULT_ACTIONS", frozenset()),
                        mock.patch("time.sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, tool, action, params):
        text = server.json.dumps(params).replace("{tmp}", server.json.dumps(self.tmp)[1:-1])
        return getattr(server, tool)(action, server.json.loads(text))


class NothingChangesTest(OnFakeResolve):
    maxDiff = None

    def build(self, *, accept=True):
        resolve = self.resolve = FakeResolve(version="21.1.2.10", page="color")
        project, timeline = resolve.project, resolve.timeline
        project.add_timeline("Other", uid="tl-b")
        day = project.root.add_folder("Day 1", uid=SUB)
        project.root.add_folder("Day 2", uid="bin-2")
        clip = project.root.add_clip("A001.mov", "/media/A001.mov", uid=CLIP)
        project.root.add_clip("A001.wav", "/media/A001.wav", uid="pool-2")
        del day
        timeline.add_track("video")
        first = timeline.add_item("A001.mov", 86400, 48, uid="item-1", clip=clip)
        timeline.add_item("A002.mov", 86448, 48, uid="item-2", clip=clip)
        for owner in (timeline, clip, first):
            owner.AddMarker(3, "Blue", "n", "", 1, "tag")
            owner.SetClipColor("Pink") if owner is not timeline else None
        first.properties.update(CropLeft=0.0, Volume=0.0, RetimeProcess=0, Text="Old")
        for owner in (timeline, clip):
            owner.SetMarkInOut(1, 20)
        clip.SetClipProperty("Proxy Media Path", "/media/proxy.mov")
        project.SetRenderSettings({"TargetDir": self.tmp})
        project.AddRenderJob()
        project.gallery.CreateGalleryStillAlbum()
        timeline.GrabStill()
        group = SimpleNamespace(GetName=lambda: "Night", SetName=lambda name: accept)
        for key, value in FIXED.items():
            resolve.answer(key, value)
        resolve.answer("Project.GetColorGroupsList", [group])
        self.storage_writes = []
        resolve.answer("Resolve.GetMediaStorage", SimpleNamespace(**{
            name: lambda *args, _name=name: self.storage_writes.append(_name) or accept
            for name in ("RevealInStorage", "AddClipMattesToMediaPool")}))
        resolve.answer("TimelineItem.GetColorGroup", SimpleNamespace(GetName=lambda: "Day"))
        self.keyframe_writes = []
        first.GetKeyframeCount = lambda prop: 1
        first.GetKeyframeAtIndex = lambda prop, index: {"frame": 5}
        first.GetPropertyAtKeyframeIndex = lambda prop, index: 0.0
        for method in ("AddKeyframe", "ModifyKeyframe", "DeleteKeyframe", "SetKeyframeInterpolation"):
            setattr(first, method, lambda *args, _name=method: self.keyframe_writes.append(_name) or accept)
        if accept:
            for method in [*READBACKS, "DeleteClips", "DeleteTimelines", "AutoSyncAudio", "SetCurrentTimeline"]:
                for owner, methods in api_listing().items():
                    if method in methods:
                        resolve.accept_only(f"{owner}.{method}")
        return resolve

    def test_rows_that_were_read_back_make_a_verified_answer(self):
        params = next(params for _, action, params in CALLS if action == "bulk_set_item_properties")
        self.build(accept=False)
        out = self.call("timeline", "bulk_set_item_properties", params)
        self.assertIs(out["verified"], True, out)
        self.assertEqual(out["_operation"]["verification"]["status"], "passed")
        self.assertNotIn("notice", out["_operation"]["lifecycle"]["readback_verification"])

    def test_no_action_says_verified(self):
        reached, wrong = set(), []
        for tool, action, params in CALLS:
            resolve = self.build()
            calls_before = dict(resolve.calls)
            name = f"{tool}.{action}"
            try:
                answer = self.call(tool, action, params)
            except Exception as exc:
                wrong.append(f"{name}: raised {type(exc).__name__}: {exc}")
                continue
            made = {key.partition(".")[2] for key, count in resolve.calls.items()
                    if count > calls_before.get(key, 0)} & (set(READBACKS) | {
                        "DeleteClips", "DeleteTimelines", "AutoSyncAudio", "SetCurrentTimeline"})
            made -= {"SetCurrentTimeline"} if name != "timeline.set_current" else set()
            made |= set(self.keyframe_writes + self.storage_writes)
            if not made and tool != "color_group":
                wrong.append(f"{name}: made no write at all: {answer}")
                continue
            reached |= made
            for where in _verified_claims(answer):
                wrong.append(f"{name}: {where} says verified, and nothing changed")
            readable = {method for method in made if not isinstance(READBACKS.get(method, ()), str)}
            if answer.get("success") and not re.search(r"'(unverified|verified)': (None|')", str(answer)):
                wrong.append(f"{name}: says success without saying that it is unchecked: {answer}")
            elif answer.get("success") and readable - {"AutoSyncAudio", *CANNOT_TELL}:
                wrong.append(f"{name}: {sorted(readable)} can be read back, and it says success: {answer}")
        if wrong:
            self.fail("\n" + "\n".join(line[:400] for line in wrong))
        self.assertEqual(set(READBACKS) - reached, set(NOT_REACHED), "add a call to CALLS for each")


#: Readable writes that cannot be told from "nothing to do" on this stand-in.
CANNOT_TELL = {
    "ModifyKeyframe": "the keyframe list shows frames, not values",
    "ImportIntoTimeline": "an import may add nothing that is counted",
    "ImportFolderFromFile": "the folder may land outside the current one",
    "RelinkClips": "Resolve accepts a relink that finds no file",
}


#: Not in Resolve's own method list: Fusion objects, and the keyframe calls some builds answer.
FUSION_OR_KEYFRAMES = {"SetInput", "SetAttrs", "AddKeyframe", "ModifyKeyframe", "DeleteKeyframe",
                       "SetKeyframeInterpolation"}


class SourceGuardTest(unittest.TestCase):
    def test_no_action_passes_on_resolves_word_alone(self):
        """`{"success": bool(x.Method(...))}` says done because Resolve said so. Use `_write`."""
        tree = ast.parse(SERVER.read_text(encoding="utf-8"))
        prefixes = ("Set", "Add", "Delete", "Clear", "Update", "Load", "Save", "Import", "Move", "Replace",
                    "Link", "Unlink", "Relink", "Rename", "Reset", "Apply", "Assign", "Remove", "Copy",
                    "Refresh", "Insert", "Select", "Finalize", "Convert", "Open")
        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if not (isinstance(key, ast.Constant) and key.value == "success"):
                    continue
                inner = value.args[0] if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                                          and value.func.id == "bool" and value.args) else value
                if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr.startswith(prefixes)):
                    found.append(f"server.py:{node.lineno} {inner.func.attr}")
        self.assertEqual(found, [])

    def test_every_write_has_a_readback_or_a_reason(self):
        text = SERVER.read_text(encoding="utf-8")
        used = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                    "_write", "_took", "_write_each", "_verified_write"):
                if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    used.add(node.args[1].value)
        self.assertEqual(used - set(READBACKS), set())

    def test_every_row_is_a_real_resolve_method(self):
        known = set().union(*api_listing().values()) | FUSION_OR_KEYFRAMES
        self.assertEqual(set(READBACKS) - known, set())


class VerdictTest(OnFakeResolve):
    """The four answers of one write, and the controls that keep honest success a success."""

    def test_a_change_that_landed_is_verified(self):
        result = server.timeline("set_name", {"name": "New"})
        self.assertTrue(result["success"])
        self.assertIs(result["verified"], True)
        self.assertEqual(result["_operation"]["verification"]["status"], "passed")
        self.assertEqual(self.resolve.timeline.name, "New")

    def test_a_write_that_changed_nothing_fails_and_shows_both_values(self):
        self.resolve.accept_only("Timeline.SetName")
        result = server.timeline("set_name", {"name": "New"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "WRITE_NOT_APPLIED")
        self.assertEqual((result["requested"], result["observed"]), (["New"], "Cut"))
        self.assertEqual(result["_operation"]["verification"]["status"], "contradiction")

    def test_an_unreadable_result_is_unverified_not_failed(self):
        for reading in (RuntimeError("bridge lost"), None):
            self.resolve.answer("Timeline.GetTrackName", reading)
            result = server.timeline("set_track_name", {"track_type": "video", "index": 1, "name": "Plates"})
            self.assertTrue(result["success"])
            self.assertIsNone(result["verified"])
            self.assertIn("unverified", result)
            self.assertEqual(result["_operation"]["verification"]["status"], "unverified")

    def test_a_refusal_is_a_failure(self):
        self.resolve.answer("Timeline.SetName", False)
        self.assertEqual(server.timeline("set_name", {"name": "New"})["success"], False)

    def test_a_value_that_is_already_set_is_verified(self):
        self.assertIs(server.timeline("set_name", {"name": "Cut"})["verified"], True)

    def test_resolve_may_round_or_respell_a_value(self):
        same = verified_write.same_value
        for wanted, got in ((24, "24.0"), ("1", True), (0.5, 0.50001), ({"Top": 1}, {"Top": "1", "Left": 0}),
                            ("a, b", "a,b")):
            self.assertTrue(same(wanted, got), (wanted, got))
        for wanted, got in ((24, "25"), ("a", "b"), ({"Top": 1}, {}), ("1", "x"), ([1], [1, 2])):
            self.assertFalse(same(wanted, got), (wanted, got))

    def test_a_different_spelling_that_was_there_before_is_not_called_verified(self):
        self.resolve.accept_only("Timeline.SetName")
        result = server.timeline("set_name", {"name": "CUT!"})
        self.assertIsNot(result.get("verified"), True)

    def test_a_changed_but_different_value_is_reported_and_unverified(self):
        class Rounds:
            value = 1.0

            def GetProperty(self, _key):
                return self.value

            def SetProperty(self, _key, value):
                self.value = value / 2
                return True
        result = verified_write.verified_write(Rounds(), "SetProperty", "Pan", 10)
        self.assertEqual((result["success"], result["verified"]), (True, None))
        self.assertIn("5.0", result["unverified"])


class ALateListTest(unittest.TestCase):
    """Resolve may answer a read from before the change; a change that did land is not a failure."""

    def delete(self, stale):
        manager = mock.Mock()
        manager.DeleteFolder.return_value = True
        manager.GetFolderListInCurrentFolder.side_effect = [["A"]] + [["A"]] * stale + [[]] * 5
        with mock.patch.object(verified_write, "_SECOND_LOOKS", (0.1, 0.4)), \
                mock.patch.object(verified_write.time, "sleep") as sleep:
            answer = verified_write.verified_write(manager, "DeleteFolder", "A")
        manager.DeleteFolder.assert_called_once_with("A")
        return answer, sleep.call_count

    def test_the_read_is_repeated_before_a_change_is_called_missing(self):
        self.assertEqual(self.delete(0), ({"success": True, "verified": True}, 0))
        self.assertEqual(self.delete(2), ({"success": True, "verified": True}, 2))
        answer, waits = self.delete(9)
        self.assertEqual((answer["success"], answer["verified"], waits), (False, False, 2))


if __name__ == "__main__":
    unittest.main()
