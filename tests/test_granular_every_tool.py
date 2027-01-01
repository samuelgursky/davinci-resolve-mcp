"""Every granular tool, called once with valid input on a stand-in built from Resolve's typed stub.

Each tool goes through the server's own call path, so a bad signature, a crash, an answer that
cannot be sent as JSON and a call Resolve does not have all show up here. A new tool without an
entry in EXAMPLES fails too: add one valid call for it.
"""

import asyncio
import contextlib
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import src.granular  # noqa: F401 - registers every granular tool
from src.granular import common
from tests.stub_resolve import World

TMP = "{tmp}"
ITEM = "item-1"
CLIP = "clip-1"
ROWS = [{"clip_id": CLIP, "start_frame": 0, "end_frame": 24, "record_frame": 0, "track_index": 1}]

#: {tool: arguments}. "{tmp}" in a string becomes this test's own folder.
EXAMPLES = {
    # folder
    "export_folder": {"folder_name": "Day 1", "export_path": TMP + "/out.drb"},
    "transcribe_folder_audio": {"folder_name": "Day 1"},
    "clear_folder_transcription": {"folder_name": "Day 1"},
    "folder_export": {"file_path": TMP + "/out.drb"},
    # gallery
    "set_gallery_album_name": {"name": "Looks"},
    "set_current_still_album": {"album_index": 0},
    "create_gallery_still_album": {"album_name": "Looks"},
    "create_gallery_power_grade_album": {"album_name": "Looks"},
    "get_still_label": {"album_index": 0, "still_index": 0},
    "set_still_label": {"album_index": 0, "still_index": 0, "label": "Hero"},
    "import_stills_to_album": {"album_index": 0, "file_paths": [TMP + "/in.dpx"]},
    "export_stills_from_album": {"album_index": 0, "folder_path": TMP + "/stills"},
    "delete_stills_from_album": {"album_index": 0, "still_indices": [0]},
    # graph
    "graph_set_lut": {"node_index": 1, "lut_path": "Film Looks/Kodak.cube"},
    "graph_get_lut": {"node_index": 1},
    "graph_set_node_cache_mode": {"node_index": 1, "cache_value": 1},
    "graph_get_node_cache_mode": {"node_index": 1},
    "graph_get_node_label": {"node_index": 1},
    "graph_get_tools_in_node": {"node_index": 1},
    "graph_set_node_enabled": {"node_index": 1, "is_enabled": False},
    "graph_apply_grade_from_drx": {"drx_path": TMP + "/in.drx"},
    "get_color_group_clips": {"group_name": "ColorGroup 1"},
    "get_color_group_pre_clip_node_graph": {"group_name": "ColorGroup 1"},
    "get_color_group_post_clip_node_graph": {"group_name": "ColorGroup 1"},
    "read_lut_file": {"name": "MCP/have.cube"},
    "install_lut_file": {"name": "new.cube", "source_path": TMP + "/in.cube"},
    "remove_lut_file": {"name": "have.cube"},
    "attenuate_lut_file": {"source": "MCP/have.cube", "strength": 0.5, "name": "half.cube"},
    # media pool
    "import_media": {"paths": [TMP + "/in.mov"]},
    "append_to_timeline": {"clip_infos": ROWS},
    "setup_multicam_timeline": {"clip_ids": ["clip-1", "clip-2"]},
    "auto_sync_audio": {"clip_ids": ["clip-1", "clip-2"], "sync_mode": "timecode"},
    "add_subfolder": {"folder_name": "Selects"},
    "import_timeline_from_file": {"file_path": TMP + "/in.xml"},
    "delete_timelines_by_id": {"timeline_ids": ["timeline-2"]},
    "set_current_media_pool_folder": {"folder_path": "Master/Day 1"},
    "delete_media_pool_clips": {"clip_ids": [CLIP]},
    "import_folder_from_file": {"file_path": TMP + "/in.drb"},
    "delete_media_pool_folders": {"folder_names": ["Day 1"]},
    "move_clips_to_folder": {"clip_ids": [CLIP], "target_folder_path": "Master/Day 1"},
    "move_media_pool_folders": {"folder_names": ["Day 1"], "target_folder_path": "Master/Day 2"},
    "get_clip_matte_list": {"clip_id": CLIP},
    "delete_clip_mattes": {"clip_id": CLIP, "matte_paths": ["/media/matte.mov"]},
    "export_media_pool_metadata": {"file_path": TMP + "/out.csv"},
    "create_stereo_clip": {"left_clip_id": "clip-1", "right_clip_id": "clip-2"},
    "set_selected_clip": {"clip_id": CLIP},
    # media pool item
    "link_proxy_media": {"clip_name": "A001.mov", "proxy_file_path": TMP + "/in.mov"},
    "unlink_proxy_media": {"clip_name": "A001.mov"},
    "replace_clip": {"clip_name": "A001.mov", "replacement_path": TMP + "/in.mov"},
    "transcribe_audio": {"clip_name": "A001.mov"},
    "clear_transcription": {"clip_name": "A001.mov"},
    "get_clip_unique_id_by_name": {"clip_name": "A001.mov"},
    "set_clip_metadata": {"clip_id": CLIP, "metadata": {"Scene": "1"}},
    "set_clip_third_party_metadata": {"clip_id": CLIP, "metadata": {"Roll": "1"}},
    "add_clip_marker": {"clip_id": CLIP, "frame_id": 4, "color": "Blue", "name": "Note"},
    "get_clip_marker_by_custom_data": {"clip_id": CLIP, "custom_data": "tag"},
    "update_clip_marker_custom_data": {"clip_id": CLIP, "frame_id": 10, "custom_data": "new"},
    "get_clip_marker_custom_data": {"clip_id": CLIP, "frame_id": 10},
    "delete_clip_markers_by_color": {"clip_id": CLIP, "color": "Blue"},
    "delete_clip_marker_at_frame": {"clip_id": CLIP, "frame_id": 10},
    "delete_clip_marker_by_custom_data": {"clip_id": CLIP, "custom_data": "tag"},
    "add_clip_flag": {"clip_id": CLIP, "color": "Blue"},
    "set_clip_color": {"clip_id": CLIP, "color": "Orange"},
    "set_clip_property": {"clip_id": CLIP, "property_name": "Comments", "property_value": "ok"},
    "set_media_pool_clip_name": {"clip_id": CLIP, "new_name": "Hero"},
    "link_clip_proxy_media": {"clip_id": CLIP, "proxy_path": TMP + "/in.mov"},
    "link_clip_full_resolution_media": {"clip_id": CLIP, "full_res_media_path": TMP + "/in.mov"},
    "replace_media_pool_clip": {"clip_id": CLIP, "new_file_path": TMP + "/in.mov"},
    "replace_media_pool_clip_preserve_sub_clip": {"clip_id": CLIP, "file_path": TMP + "/in.mov"},
    "set_clip_mark_in_out": {"clip_id": CLIP, "mark_in": 0, "mark_out": 10},
    # media storage
    "get_media_storage_subfolders": {"folder_path": TMP},
    "get_media_storage_files": {"folder_path": TMP},
    "reveal_in_media_storage": {"file_path": TMP + "/in.mov"},
    "add_items_to_media_pool_from_storage": {"file_paths": [TMP + "/in.mov"]},
    "add_clip_mattes_to_media_pool": {"media_pool_item_id": CLIP, "matte_paths": [TMP + "/in.mov"]},
    "add_timeline_mattes_to_media_pool": {"timeline_item_index": 0, "matte_paths": [TMP + "/in.mov"]},
    # project
    "set_project_setting": {"setting_name": "timelineFrameRate", "setting_value": "25"},
    "open_project": {"name": "Old"},
    "create_project": {"name": "New"},
    "set_cache_mode": {"mode": "auto"},
    "set_optimized_media_mode": {"mode": "on"},
    "set_proxy_mode": {"mode": "auto"},
    "set_proxy_quality": {"quality": "quarter"},
    "set_cache_path": {"path_type": "local", "path": TMP},
    "create_cloud_project_tool": {"project_name": "Cloud", "project_media_path": TMP},
    "load_cloud_project_tool": {"project_name": "Cloud", "project_media_path": TMP, "sync_mode": "proxy_only"},
    "import_cloud_project_tool": {"file_path": TMP + "/in.drp", "project_name": "Cloud", "project_media_path": TMP},
    "restore_cloud_project_tool": {"folder_path": TMP, "project_name": "Cloud", "project_media_path": TMP},
    "load_cloud_project": {"project_name": "Cloud", "project_media_path": TMP},
    "set_project_property_tool": {"property_name": "timelineFrameRate", "property_value": "25"},
    "set_timeline_format_tool": {"width": 1920, "height": 1080, "frame_rate": 25},
    "set_superscale_settings_tool": {"enabled": True, "quality": 2},
    "set_color_science_mode_tool": {"mode": "YRGB"},
    "set_color_space_tool": {"color_space": "Rec.709"},
    "archive_project": {"project_name": "Demo", "archive_path": TMP + "/out.dra", "acknowledge_trap": True},
    "delete_project": {"project_name": "Old"},
    "create_project_folder": {"folder_name": "Client"},
    "delete_project_folder": {"folder_name": "Archive"},
    "open_project_folder": {"folder_name": "Archive"},
    "import_project_from_file": {"file_path": TMP + "/in.drp"},
    "export_project_to_file": {"project_name": "Demo", "file_path": TMP + "/out.drp"},
    "restore_project": {"file_path": TMP},
    "set_current_database": {"db_info": {"DbType": "Disk", "DbName": "Local Database"}},
    "set_project_name": {"name": "Demo 2"},
    "get_timeline_by_index": {"index": 1},
    "set_project_preset": {"preset_name": "HD"},
    "delete_render_job": {"job_id": "job-1"},
    "start_rendering_jobs": {"job_ids": ["job-1"]},
    "load_render_preset": {"preset_name": "ProRes"},
    "save_as_new_render_preset": {"preset_name": "Mine"},
    "delete_render_preset": {"preset_name": "ProRes"},
    "set_render_settings": {"settings": {"ExportAudio": True}},
    "get_render_job_status": {"job_id": "job-1"},
    "get_render_codecs": {"format_name": "mov"},
    "set_current_render_format_and_codec": {"format_name": "mov", "codec_name": "H264"},
    "set_current_render_mode": {"mode": 1},
    "get_render_resolutions": {"format_name": "mov", "codec_name": "H264"},
    "insert_audio_to_current_track": {"file_path": TMP + "/in.wav"},
    "load_burn_in_preset": {"preset_name": "Dailies"},
    "export_current_frame_as_still": {"file_path": TMP + "/out.png"},
    "add_color_group": {"group_name": "Night"},
    "delete_color_group": {"group_name": "ColorGroup 1"},
    "rename_color_group": {"group_name": "ColorGroup 1", "new_name": "Night"},
    "apply_fairlight_preset_to_current_timeline": {"preset_name": "Dialogue"},
    "render_with_quick_export": {"preset_name": "H.264 Master", "target_dir": TMP},
    "generate_speech": {"text_input": "Hello", "voice_model": "Female 1", "speed": 1.5},
    # application
    "switch_page": {"page": "color"},
    "object_help": {"object_type": "timeline"},
    "inspect_custom_object": {"object_path": "GetProjectManager()"},
    "save_layout_preset_tool": {"preset_name": "Mine"},
    "load_layout_preset_tool": {"preset_name": "Mine"},
    "export_layout_preset_tool": {"preset_name": "Mine", "export_path": TMP + "/out.preset"},
    "import_layout_preset_tool": {"import_path": TMP + "/in.preset"},
    "delete_layout_preset_tool": {"preset_name": "Mine"},
    "update_layout_preset": {"preset_name": "Mine"},
    "import_render_preset": {"preset_path": TMP + "/in.xml"},
    "export_render_preset": {"preset_name": "ProRes", "export_path": TMP + "/presets"},
    "import_burn_in_preset": {"preset_path": TMP + "/in.xml"},
    "export_burn_in_preset": {"preset_name": "Dailies", "export_path": TMP + "/presets"},
    "set_keyframe_mode": {"mode": 1},
    "delete_burn_in_preset": {"preset_name": "Dailies"},
    "save_user_preferences_preset": {"preset_name": "Mine"},
    "load_user_preferences_preset": {"preset_name": "Mine"},
    "delete_user_preferences_preset": {"preset_name": "Mine"},
    "import_user_preferences_preset": {"import_path": TMP + "/in.preset"},
    "export_user_preferences_preset": {"preset_name": "Mine", "export_path": TMP + "/out.preset"},
    "search_resolve_api": {"pattern": "AddMarker", "source": "shipped"},
    "describe_resolve_api": {"symbol": "Timeline.AddMarker", "source": "shipped"},
    "get_resolve_api_surface": {"source": "shipped"},
    "get_audio_render_codecs": {"format": "wav"},
    "set_timeline_item_speed": {"options": {"Percentage": 50.0}},
    "set_timeline_item_fades": {"options": {"FadeIn": 5}},
    "add_timeline_item_transition": {"options": {
        "type": "Cross Dissolve", "category": "simple", "position": "start", "alignment": "center"}},
    "create_multicam_clip": {"clip_ids": ["clip-1", "clip-2"]},
    "set_timeline_output_blanking": {"options": {"Top": 10.0}},
    "set_timeline_item_output_blanking": {"options": {"Top": 10.0}},
    "set_timeline_item_use_timeline_for_output_blanking": {"use_timeline": True},
    "normalize_timeline_audio_level": {"item_ids": ["item-9"]},
    "auto_align_timeline_clips": {"item_ids": ["item-1", "item-2"]},
    "validate_dctl_native": {"source": "__DEVICE__ float3 transform() {}"},
    "encrypt_dctl_native": {"input_path": TMP + "/in.dctl", "output_path": TMP + "/out.dctle"},
    # timeline
    "create_timeline": {"name": "Cut C"},
    "set_current_timeline": {"name": "Cut B"},
    "timeline_set_name": {"name": "Cut A v2"},
    "timeline_set_start_timecode": {"timecode": "02:00:00:00"},
    "timeline_set_current_timecode": {"timecode": "01:00:02:00"},
    "timeline_add_track": {"track_type": "audio", "audio_type": "stereo"},
    "timeline_delete_track": {"track_type": "video", "track_index": 1},
    "timeline_get_track_sub_type": {"track_type": "audio", "track_index": 1},
    "timeline_set_track_enable": {"track_type": "video", "track_index": 1, "enabled": False},
    "timeline_get_is_track_enabled": {"track_type": "video", "track_index": 1},
    "timeline_set_track_lock": {"track_type": "video", "track_index": 1, "locked": True},
    "timeline_get_is_track_locked": {"track_type": "video", "track_index": 1},
    "timeline_get_voice_isolation_state": {"track_index": 1},
    "timeline_set_voice_isolation_state": {"track_index": 1, "state": {"isEnabled": True, "amount": 50}},
    "timeline_delete_clips": {"clip_ids": [ITEM]},
    "timeline_set_clips_linked": {"clip_ids": ["item-1", "item-2"], "linked": True},
    "timeline_add_marker": {"frame_id": 4, "color": "Blue", "name": "Note"},
    "timeline_get_marker_by_custom_data": {"custom_data": "tag"},
    "timeline_update_marker_custom_data": {"frame_id": 10, "custom_data": "new"},
    "timeline_get_marker_custom_data": {"frame_id": 10},
    "timeline_delete_markers_by_color": {"color": "Blue"},
    "timeline_delete_marker_at_frame": {"frame_id": 10},
    "timeline_delete_marker_by_custom_data": {"custom_data": "tag"},
    "timeline_get_track_name": {"track_type": "video", "track_index": 1},
    "timeline_set_track_name": {"track_type": "video", "track_index": 1, "name": "Main"},
    "timeline_create_compound_clip": {"clip_ids": ["item-1", "item-2"], "name": "Scene"},
    "timeline_create_fusion_clip": {"clip_ids": [ITEM]},
    "timeline_import_into": {"file_path": TMP + "/in.aaf"},
    "timeline_export": {"file_path": TMP + "/out.edl", "export_type": "EXPORT_EDL"},
    "timeline_insert_generator": {"generator_name": "10 Step"},
    "timeline_insert_fusion_generator": {"generator_name": "Noise Gradient"},
    "timeline_insert_ofx_generator": {"generator_name": "Grid"},
    "timeline_insert_title": {"title_name": "Text"},
    "timeline_insert_fusion_title": {"title_name": "Text+"},
    "timeline_create_subtitles_from_audio": {"language": "english", "line_break": "single"},
    "timeline_set_mark_in_out": {"mark_in": 0, "mark_out": 24},
    "create_timeline_from_clips": {"name": "Built", "clip_infos": ROWS},
    "set_timeline_setting": {"setting_name": "timelineFrameRate", "setting_value": "25"},
    # timeline item
    "set_timeline_item_transform": {"timeline_item_id": ITEM, "property_name": "Rotation", "property_value": 5.0},
    "set_timeline_item_crop": {"timeline_item_id": ITEM, "crop_type": "Left", "crop_value": 0.1},
    "set_timeline_item_composite": {"timeline_item_id": ITEM, "composite_mode": "Screen", "opacity": 0.5},
    "set_timeline_item_retime": {"timeline_item_id": ITEM, "speed": 0.5, "process": "OpticalFlow"},
    "set_timeline_item_stabilization": {"timeline_item_id": ITEM, "enabled": True},
    "set_timeline_item_audio": {"timeline_item_id": "item-9", "volume": 1.0},
    "add_keyframe": {"timeline_item_id": ITEM, "property_name": "Pan", "frame": 86410, "value": 5.0},
    "modify_keyframe": {"timeline_item_id": ITEM, "property_name": "Pan", "frame": 86410, "new_value": 5.0},
    "delete_keyframe": {"timeline_item_id": ITEM, "property_name": "Pan", "frame": 86410},
    "set_keyframe_interpolation": {"timeline_item_id": ITEM, "property_name": "Pan", "frame": 86410,
                                   "interpolation_type": "Linear"},
    "enable_keyframes": {"timeline_item_id": ITEM},
    "ti_set_name": {"name": "Hero"},
    "ti_set_property": {"property_name": "Pan", "property_value": 5.0},
    "ti_add_marker": {"frame_id": 4, "color": "Blue", "name": "Note"},
    "ti_delete_markers_by_color": {"color": "Blue"},
    "ti_delete_marker_at_frame": {"frame_id": 10},
    "ti_delete_marker_by_custom_data": {"custom_data": "tag"},
    "ti_get_marker_by_custom_data": {"custom_data": "tag"},
    "ti_update_marker_custom_data": {"frame_id": 10, "custom_data": "new"},
    "ti_get_marker_custom_data": {"frame_id": 10},
    "ti_add_flag": {"color": "Blue"},
    "ti_set_clip_color": {"color": "Orange"},
    "ti_import_fusion_comp": {"file_path": TMP + "/in.comp"},
    "ti_export_fusion_comp": {"file_path": TMP + "/out.comp"},
    "ti_delete_fusion_comp": {"comp_name": "Composition 1"},
    "ti_load_fusion_comp": {"comp_name": "Composition 1"},
    "ti_rename_fusion_comp": {"old_name": "Composition 1", "new_name": "Title"},
    "ti_add_version": {"version_name": "Alt"},
    "ti_delete_version": {"version_name": "Version 1"},
    "ti_load_version": {"version_name": "Version 1"},
    "ti_rename_version": {"old_name": "Version 1", "new_name": "Alt"},
    "ti_set_cdl": {"cdl": {"NodeIndex": "1", "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1",
                           "Saturation": "1"}},
    "ti_add_take": {"media_pool_item_id": "clip-2"},
    "ti_select_take": {"take_index": 1},
    "ti_delete_take": {"take_index": 1},
    "ti_copy_grades": {"target_item_indices": [1], "acknowledge_trap": True},
    "ti_set_clip_enabled": {"enabled": False},
    "ti_load_burn_in_preset": {"preset_name": "Dailies"},
    "ti_set_voice_isolation_state": {"state": {"isEnabled": True, "amount": 50}},
    "ti_assign_to_color_group": {"group_name": "ColorGroup 1"},
    "ti_export_lut": {"export_type": "EXPORT_LUT_33PTCUBE", "path": TMP + "/out.cube"},
    "ti_set_color_output_cache": {"enabled": True},
    "ti_set_fusion_output_cache": {"enabled": True},
    "get_fusion_comp_by_name": {"comp_name": "Composition 1"},
    "ti_get_stereo_floating_window_params": {"eye": "left"},
}
#: Tools whose one valid call needs nothing but a clip id.
for _name in ("get_clip_metadata", "get_clip_third_party_metadata", "get_clip_media_id", "get_clip_markers",
              "get_clip_flag_list", "clear_clip_flags", "get_clip_color", "clear_clip_color", "get_clip_property",
              "unlink_clip_proxy_media", "monitor_clip_growing_file", "transcribe_clip_audio",
              "clear_clip_transcription", "get_clip_audio_mapping", "get_clip_mark_in_out",
              "clear_clip_mark_in_out", "perform_clip_audio_classification", "clear_clip_audio_classification",
              "analyze_clip_for_intellisearch", "analyze_clip_for_slate", "remove_clip_motion_blur",
              "get_clip_timeline", "get_media_pool_item_transcription"):
    EXAMPLES[_name] = {"clip_id": CLIP}

#: Valid calls a tool refuses on purpose, and a piece of the reason it must give.
REFUSES = dict.fromkeys(
    ("add_keyframe", "modify_keyframe", "delete_keyframe", "set_keyframe_interpolation"),
    "is not available on this Resolve build")
#: Resolve has no such timeline item property on any build, and answers False.
REFUSES.update(set_timeline_item_stabilization="Failed to set some stabilization properties",
               set_timeline_item_audio="Failed to set audio properties", enable_keyframes="Failed")


def call_tool(name, arguments):
    """The tool's answer as the client gets it, or the error it raised as text."""
    try:
        answer = asyncio.run(common.mcp._tool_manager.call_tool(name, arguments))
        # What the SDK checks before it sends the answer: a dict from a tool that says it returns text fails.
        common.mcp._tool_manager._tools[name].fn_metadata.convert_result(answer)
        return json.loads(json.dumps(answer))
    except Exception as exc:  # noqa: BLE001 - a crash is a finding, and the message names it
        return {"error": f"CRASHED: {exc}"}


def problem_in(answer):
    """Why this answer is not a success, or None."""
    said = answer.get("error") if isinstance(answer, dict) else answer
    if "reading it back shows no change" in str(said):
        return None  # the stand-in accepts every write and remembers none
    if isinstance(answer, dict):
        if answer.get("error"):
            return str(answer["error"])
        if answer.get("success") is False:
            return f"success is False: {answer}"
    if isinstance(answer, str) and answer.lower().startswith(("error", "fail", "could not", "not connected")):
        return answer
    if isinstance(answer, list) and any(isinstance(row, dict) and row.get("error") for row in answer):
        return str(answer)
    return None


class OnStubResolve(unittest.TestCase):
    """Points every granular module, and the compound server, at one `World`."""

    def setUp(self):
        self.world = World()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="every-tool-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._files()
        self.addCleanup(common.CONFIRM_TOKENS.tokens.clear)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        import src.server as server
        # Each World starts with its own approved render folder, before
        # individual tests can make the project or its manager unavailable.
        self._patch(server._render_target, "_target_dirs", {self.world.project.uid: self.tmp})
        self._patch(server._render_target, "_preset_in_use", {})
        modules = [m for n, m in sys.modules.items() if n.startswith("src.granular.")] + [server]
        for module in modules:
            if "get_resolve" in vars(module):
                self._patch(module, "get_resolve", lambda: self.world.resolve)
            if "_resolve_safe_dir" in vars(module):
                self._patch(module, "_resolve_safe_dir", lambda path: path)
        # Nothing here may start, quit or wait for a program, or touch the real LUT folder.
        from src.granular import resolve_control
        for name in ("quit_resolve_app", "restart_resolve_app"):
            self._patch(resolve_control, name, lambda *a, **k: {"success": True, "exited": True, "note": ""})
        for name in ("subprocess.run", "subprocess.Popen"):
            patcher = mock.patch(name, side_effect=AssertionError("a granular tool started a program"))
            patcher.start()
            self.addCleanup(patcher.stop)
        self._patch(sys.modules["src.utils.quick_export"], "decode_problem", lambda *a, **k: None)
        for module in ("src.utils.lut_files", "src.utils.lut_paths"):
            self._patch(sys.modules[module], "master_lut_dir", lambda: os.path.join(self.tmp, "LUT"))
        for patcher in (mock.patch.dict(os.environ, {
                "DAVINCI_RESOLVE_MCP_OUTPUT_DIR": self.tmp,
                "DAVINCI_RESOLVE_MCP_MEDIA_ANALYSIS_PREFS": os.path.join(self.tmp, "prefs.json")}),
                mock.patch("time.sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _files(self):
        cube = "LUT_3D_SIZE 2\n" + "".join(
            f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1))
        for folder in ("stills", "presets", os.path.join("LUT", "MCP")):
            os.makedirs(os.path.join(self.tmp, folder))
        files = {f"in.{kind}": "x" for kind in ("dpx", "drx", "mov", "wav", "xml", "drb", "drp", "aaf", "comp",
                                                "preset", "dctl")}
        files["in.comp"] = "{ Tools = ordered() {} }"
        files["in.cube"] = files[os.path.join("LUT", "MCP", "have.cube")] = cube
        for name, text in files.items():
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as handle:
                handle.write(text)

    def _patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, name, arguments=None):
        """Call a tool, confirming once when it asks to be confirmed."""
        arguments = json.loads(json.dumps(arguments or {}).replace(TMP, json.dumps(self.tmp)[1:-1]))
        answer = call_tool(name, arguments)
        if isinstance(answer, dict) and answer.get("status") == "confirmation_required":
            answer = call_tool(name, {**arguments, "confirm_token": answer["confirm_token"]})
        return answer


class EveryToolTest(OnStubResolve):
    maxDiff = None

    def test_every_tool_has_one_valid_example(self):
        needs = {name for name, tool in common.mcp._tool_manager._tools.items()
                 if tool.parameters.get("required") and name not in EXAMPLES}
        self.assertEqual(sorted(needs), [], "add one valid call to EXAMPLES")
        self.assertEqual(sorted((set(EXAMPLES) | set(REFUSES)) - set(common.mcp._tool_manager._tools)), [])

    def test_every_tool_works_with_valid_input(self):
        problems = []
        for name in sorted(common.mcp._tool_manager._tools):
            with contextlib.redirect_stdout(io.StringIO()):
                self.doCleanups()
                self.setUp()
                answer = self.call(name, EXAMPLES.get(name))
            found = problem_in(answer)
            if name in REFUSES:
                if not found or REFUSES[name] not in found:
                    problems.append(f"{name}: should refuse with {REFUSES[name]!r}, answered {answer}")
                found = None
            if found or self.world.misuse:
                problems.append(f"{name}: {found or ''} {self.world.misuse or ''}".strip())
        self.assertEqual(problems, [], "\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
