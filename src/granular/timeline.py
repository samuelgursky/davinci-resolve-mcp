"""Timeline resources and operations."""

from src.granular.common import *  # noqa: F401,F403

from src.utils import screen_notes
from src.utils.marker_moves import COLOR_HINT, empty_selector_error
from src.utils.page_lock import color_page_for_thumbnails, restoring_page
from src.utils.resolve_writes import set_current_timeline as switch_timeline, describe_switch_failure
from src.utils.replace_item import item_id
from src.granular.compound import compound, counted
from src.granular.targets import track_items_by_ids
from src.utils.studio_only import studio_refusal
from src.granular.thumbnail import fit_thumbnail

resolve = ResolveProxy()

@mcp.resource("resolve://timelines")
def list_timelines() -> List[str]:
    """List all timelines in the current project."""
    logger.info("Received request to list timelines")
    
    if not resolve:
        logger.error("Not connected to DaVinci Resolve")
        return ["Error: Not connected to DaVinci Resolve"]
    
    project_manager = resolve.GetProjectManager()
    if not project_manager:
        logger.error("Failed to get Project Manager")
        return ["Error: Failed to get Project Manager"]
    
    current_project = project_manager.GetCurrentProject()
    if not current_project:
        logger.error("No project currently open")
        return ["Error: No project currently open"]
    
    timeline_count = current_project.GetTimelineCount()
    logger.info(f"Timeline count: {timeline_count}")
    
    timelines = []
    
    for i in range(1, timeline_count + 1):
        timeline = current_project.GetTimelineByIndex(i)
        if timeline:
            timeline_name = timeline.GetName()
            timelines.append(timeline_name)
            logger.info(f"Found timeline {i}: {timeline_name}")
    
    if not timelines:
        logger.info("No timelines found in the current project")
        return ["No timelines found in the current project"]
    
    logger.info(f"Returning {len(timelines)} timelines: {', '.join(timelines)}")
    return timelines


@mcp.resource("resolve://current-timeline")
def get_current_timeline() -> Dict[str, Any]:
    """Get information about the current timeline."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return {"error": "No timeline currently active"}
    
    # Get basic timeline information
    result = {
        "name": current_timeline.GetName(),
        "fps": current_timeline.GetSetting("timelineFrameRate"),
        "resolution": {
            "width": current_timeline.GetSetting("timelineResolutionWidth"),
            "height": current_timeline.GetSetting("timelineResolutionHeight")
        },
        "duration": current_timeline.GetEndFrame() - current_timeline.GetStartFrame()
    }
    
    return result


@mcp.tool()
def create_timeline(name: str) -> str:
    """Create a new timeline with the given name.
    
    Args:
        name: The name for the new timeline
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    if not name:
        return "Error: Timeline name cannot be empty"
    
    project_manager = resolve.GetProjectManager()
    if not project_manager:
        return "Error: Failed to get Project Manager"
    
    current_project = project_manager.GetCurrentProject()
    if not current_project:
        return "Error: No project currently open"
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return "Error: Failed to get Media Pool"
    
    timeline = media_pool.CreateEmptyTimeline(name)
    if timeline:
        return f"Successfully created timeline '{name}'"
    else:
        return f"Failed to create timeline '{name}'"


@mcp.tool()
@granular_destructive_op()
def set_current_timeline(name: str) -> str:
    """Switch to a timeline by name.
    
    Args:
        name: The name of the timeline to set as current
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    if not name:
        return "Error: Timeline name cannot be empty"
    
    project_manager = resolve.GetProjectManager()
    if not project_manager:
        return "Error: Failed to get Project Manager"
    
    current_project = project_manager.GetCurrentProject()
    if not current_project:
        return "Error: No project currently open"
    
    named = []
    for i in range(1, (current_project.GetTimelineCount() or 0) + 1):
        timeline = current_project.GetTimelineByIndex(i)
        if timeline and timeline.GetName() == name:
            named.append(timeline)
    if not named:
        return f"Error: Timeline '{name}' not found"
    if len(named) > 1:
        ids = ", ".join(str(timeline.GetUniqueId()) for timeline in named)
        return f"Error: {len(named)} timelines are named '{name}' ({ids}). Nothing was changed; rename one first."
    switched, detail = switch_timeline(current_project, named[0])
    if switched:
        return f"Successfully switched to timeline '{name}'"
    return (f"Failed to switch to timeline '{name}': SetCurrentTimeline returned {detail.get('returned')!r} and the "
            f"current timeline is {detail.get('current_timeline_id')!r}")


@mcp.resource("resolve://timeline-clips")
def list_timeline_clips() -> List[Dict[str, Any]]:
    """List all clips in the current timeline."""
    pm, current_project = get_current_project()
    if not current_project:
        return [{"error": "No project currently open"}]
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return [{"error": "No timeline currently active"}]
    
    try:
        # Get all tracks in the timeline
        # Video tracks are 1-based index (1 is first track)
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        clips = []
        
        # Process video tracks
        for track_index in range(1, video_track_count + 1):
            track_items = current_timeline.GetItemListInTrack("video", track_index)
            if track_items:
                for item in track_items:
                    clips.append({
                        "name": item.GetName(),
                        "type": "video",
                        "track": track_index,
                        "start_frame": item.GetStart(),
                        "end_frame": item.GetEnd(),
                        "duration": item.GetDuration()
                    })
        
        # Process audio tracks
        for track_index in range(1, audio_track_count + 1):
            track_items = current_timeline.GetItemListInTrack("audio", track_index)
            if track_items:
                for item in track_items:
                    clips.append({
                        "name": item.GetName(),
                        "type": "audio",
                        "track": track_index,
                        "start_frame": item.GetStart(),
                        "end_frame": item.GetEnd(),
                        "duration": item.GetDuration()
                    })
        
        if not clips:
            return [{"info": "No clips found in the current timeline"}]
        
        return clips
    except Exception as e:
        return [{"error": f"Error listing timeline clips: {str(e)}"}]


@mcp.tool()
def list_timelines_tool() -> List[str]:
    """List all timelines in the current project as a tool."""
    logger.info("Received request to list timelines via tool")
    return list_timelines()


@mcp.tool()
@granular_destructive_op()
def timeline_set_name(name: str) -> Dict[str, Any]:
    """Rename the current timeline.

    Args:
        name: New name for the timeline.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetName", name, name=name)


@mcp.tool()
@granular_destructive_op()
def timeline_set_start_timecode(timecode: str) -> Dict[str, Any]:
    """Set the start timecode of the current timeline.

    Args:
        timecode: Timecode string (e.g. '01:00:00:00').
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetStartTimecode", timecode, timecode=timecode)


@mcp.tool()
def timeline_get_current_timecode() -> Dict[str, Any]:
    """Get the current playhead timecode."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return {"timecode": tl.GetCurrentTimecode()}


@mcp.tool()
@granular_destructive_op()
def timeline_set_current_timecode(timecode: str) -> Dict[str, Any]:
    """Set the playhead to a specific timecode.

    Args:
        timecode: Timecode string (e.g. '01:00:05:00').
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    result = bool(tl.SetCurrentTimecode(timecode))
    actual = tl.GetCurrentTimecode()
    # Drop-frame and non-drop timecodes differ only in the separator before the frames.
    landed = str(actual or "").replace(";", ":") == timecode.replace(";", ":")
    answer = {"success": result and (landed or not actual), "timecode": timecode,
              "verified": landed if actual else None, "actual": actual or None}
    if answer["success"] and not actual:
        answer["unverified"] = "Resolve did not say where the playhead is."
    if actual and not landed:
        answer["error"] = f"The playhead is at {actual}, not {timecode}"
    return answer


@mcp.tool()
def timeline_add_track(
    track_type: str,
    audio_type: Optional[str] = None,
    index: Optional[int] = None,
) -> Dict[str, Any]:
    """Add a new track to the timeline.

    Mirrors Timeline.AddTrack(trackType, {newTrackOptions}) per docs line 327.

    Args:
        track_type: 'video', 'audio', or 'subtitle'.
        audio_type: For audio tracks: 'mono', 'stereo', 'lrc', 'lcr', 'lrcs', 'lcrs',
            'quad', '5.0', '5.0film', '5.1', '5.1film', '7.0', '7.0film', '7.1',
            '7.1film', 'adaptive1' through 'adaptive36'. Defaults to 'mono' for audio
            tracks if omitted.
        index: 1-based track index where 1 <= index <= GetTrackCount(track_type) + 1.
            If omitted or out of bounds, the track is appended.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    options: Dict[str, Any] = {}
    if audio_type is not None:
        options["audioType"] = audio_type
    if index is not None:
        options["index"] = index
    return _write(tl, "AddTrack", track_type, *([options] if options else []), track_type=track_type)


@mcp.tool()
@granular_destructive_op()
def timeline_delete_track(track_type: str, track_index: int,
                          confirm_token: Optional[str] = None) -> Dict[str, Any]:
    """Delete a track from the timeline.

    Args:
        track_type: 'video', 'audio', or 'subtitle'.
        track_index: 1-based track index to delete.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    return compound("timeline", "delete_track", {"track_type": track_type, "index": track_index}, confirm_token)


@mcp.tool()
def timeline_get_track_sub_type(track_type: str, track_index: int) -> Dict[str, Any]:
    """Get the sub-type of a track (e.g. mono, stereo for audio).

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    sub = tl.GetTrackSubType(track_type, track_index)
    return {"track_type": track_type, "track_index": track_index, "sub_type": sub if sub else ""}


@mcp.tool()
@granular_destructive_op()
def timeline_set_track_enable(track_type: str, track_index: int, enabled: bool) -> Dict[str, Any]:
    """Enable or disable a track.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
        enabled: True to enable, False to disable.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetTrackEnable", track_type, track_index, enabled)


@mcp.tool()
def timeline_get_is_track_enabled(track_type: str, track_index: int) -> Dict[str, Any]:
    """Check if a track is enabled.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    enabled = tl.GetIsTrackEnabled(track_type, track_index)
    return {"enabled": bool(enabled)}


@mcp.tool()
@granular_destructive_op()
def timeline_set_track_lock(track_type: str, track_index: int, locked: bool) -> Dict[str, Any]:
    """Lock or unlock a track.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
        locked: True to lock, False to unlock.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetTrackLock", track_type, track_index, locked)


@mcp.tool()
def timeline_get_is_track_locked(track_type: str, track_index: int) -> Dict[str, Any]:
    """Check if a track is locked.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    locked = tl.GetIsTrackLocked(track_type, track_index)
    return {"locked": bool(locked)}


@mcp.tool()
def timeline_get_voice_isolation_state(track_index: int) -> Dict[str, Any]:
    """Get voice isolation state for an audio track.

    Args:
        track_index: 1-based audio track index.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    missing = _requires_method(tl, "GetVoiceIsolationState", "20.1")
    if missing:
        return missing
    state = tl.GetVoiceIsolationState(track_index)
    return {"state": state if state else {"isEnabled": False, "amount": 0}}


@mcp.tool()
@granular_destructive_op()
def timeline_set_voice_isolation_state(track_index: int, state: Dict[str, Any]) -> Dict[str, Any]:
    """Set voice isolation state for an audio track.

    Args:
        track_index: 1-based audio track index.
        state: Dict with isEnabled (bool) and amount (0-100).
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    missing = _requires_method(tl, "SetVoiceIsolationState", "20.1")
    if missing:
        return missing
    return _write(tl, "SetVoiceIsolationState", track_index, state)


@mcp.tool()
@granular_destructive_op()
def timeline_delete_clips(clip_ids: List[str], track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete clips from the timeline.

    Args:
        clip_ids: List of clip unique IDs to delete.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    items, refused = track_items_by_ids(tl, clip_ids, track_type, track_index)
    if refused:
        return refused
    return counted(compound("timeline", "delete_clips", {"clip_ids": [i.GetUniqueId() for i in items]}),
                   "deleted", len(items))


@mcp.tool()
@granular_destructive_op()
def timeline_set_clips_linked(clip_ids: List[str], linked: bool, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Link or unlink clips in the timeline.

    Args:
        clip_ids: List of clip unique IDs.
        linked: True to link, False to unlink.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    targets, refused = track_items_by_ids(tl, clip_ids, track_type, track_index)
    if refused:
        return refused
    return _write(tl, "SetClipsLinked", targets, linked)


@mcp.tool()
def timeline_add_marker(frame_id: int, color: str, name: str, note: str = "", duration: int = 1, custom_data: str = "") -> Dict[str, Any]:
    """Add a marker to the current timeline.

    Args:
        frame_id: Frame number for the marker, relative to the timeline start
            (frame 0 = first frame, even when the timeline starts at 01:00:00:00).
        color: Marker color (Blue, Cyan, Green, Yellow, Red, Pink, Purple, Fuchsia, Rose, Lavender, Sky, Mint, Lemon, Sand, Cocoa, Cream).
        name: Marker name.
        note: Marker note. Default: empty.
        duration: Duration in frames. Default: 1.
        custom_data: Custom data string. Default: empty.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "AddMarker", frame_id, color, name, note, duration, custom_data)


@mcp.tool()
def timeline_get_markers() -> Dict[str, Any]:
    """Get all markers on the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    markers = tl.GetMarkers()
    return {"markers": markers if markers else {}}


@mcp.tool()
def timeline_get_marker_by_custom_data(custom_data: str) -> Dict[str, Any]:
    """Find a timeline marker by its custom data.

    Args:
        custom_data: Custom data string to search for.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    marker = tl.GetMarkerByCustomData(custom_data)
    return {"marker": marker if marker else {}}


@mcp.tool()
def timeline_update_marker_custom_data(frame_id: int, custom_data: str) -> Dict[str, Any]:
    """Update the custom data of a timeline marker.

    Args:
        frame_id: Frame number of the marker.
        custom_data: New custom data string.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "UpdateMarkerCustomData", frame_id, custom_data)


@mcp.tool()
def timeline_get_marker_custom_data(frame_id: int) -> Dict[str, Any]:
    """Get the custom data of a timeline marker.

    Args:
        frame_id: Frame number of the marker.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    data = tl.GetMarkerCustomData(frame_id)
    return {"frame_id": frame_id, "custom_data": data if data else ""}


@mcp.tool()
@granular_destructive_op()
def timeline_delete_markers_by_color(color: str) -> Dict[str, Any]:
    """Delete all timeline markers of a specific color.

    Args:
        color: Color of markers to delete. Use 'All' to delete every marker.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    refusal = empty_selector_error(color, "color", hint=COLOR_HINT)
    if refusal:
        return {"error": refusal}
    return _write(tl, "DeleteMarkersByColor", color)


@mcp.tool()
@granular_destructive_op()
def timeline_delete_marker_at_frame(frame_id: int) -> Dict[str, Any]:
    """Delete a timeline marker at a specific frame.

    Args:
        frame_id: Frame number of the marker.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "DeleteMarkerAtFrame", frame_id)


@mcp.tool()
@granular_destructive_op()
def timeline_delete_marker_by_custom_data(custom_data: str) -> Dict[str, Any]:
    """Delete a timeline marker by custom data.

    Args:
        custom_data: Custom data of the marker to delete.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    refusal = empty_selector_error(custom_data, "custom_data")
    if refusal:
        return {"error": refusal}
    return _write(tl, "DeleteMarkerByCustomData", custom_data)


@mcp.tool()
def timeline_get_track_name(track_type: str, track_index: int) -> Dict[str, Any]:
    """Get the name of a track.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    name = tl.GetTrackName(track_type, track_index)
    return {"track_name": name if name else ""}


@mcp.tool()
@granular_destructive_op()
def timeline_set_track_name(track_type: str, track_index: int, name: str) -> Dict[str, Any]:
    """Set the name of a track.

    Args:
        track_type: 'video' or 'audio'.
        track_index: 1-based track index.
        name: New track name.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetTrackName", track_type, track_index, name)


@mcp.tool()
def timeline_duplicate() -> Dict[str, Any]:
    """Duplicate the current timeline. The original stays current; `current` names the one that is."""
    answer = compound("timeline", "duplicate", {})
    if "id" in answer:
        answer["unique_id"] = answer.pop("id")
    return answer


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def timeline_create_compound_clip(
    clip_ids: List[str],
    track_type: str = "video",
    track_index: int = 1,
    name: Optional[str] = None,
    start_timecode: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a compound clip from selected items.

    Mirrors Timeline.CreateCompoundClip([timelineItems], {clipInfo}) per docs line 369.

    Args:
        clip_ids: List of timeline item unique IDs.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
        name: Optional name for the compound clip; maps to clipInfo.name.
        start_timecode: Optional start timecode (e.g. "01:00:00:00"); maps to clipInfo.startTimecode.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    targets, refused = track_items_by_ids(tl, clip_ids, track_type, track_index)
    if refused:
        return refused
    clip_info: Dict[str, Any] = {}
    if name is not None:
        clip_info["name"] = name
    if start_timecode is not None:
        clip_info["startTimecode"] = start_timecode
    if clip_info:
        result = tl.CreateCompoundClip(targets, clip_info)
    else:
        result = tl.CreateCompoundClip(targets)
    if not result:
        return {"success": False, "error": "Failed to create compound clip"}
    return {
        "success": True,
        "name": result.GetName() if _has_method(result, "GetName") else None,
        "unique_id": result.GetUniqueId() if _has_method(result, "GetUniqueId") else None,
    }


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def timeline_create_fusion_clip(clip_ids: List[str], track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Create a Fusion clip from selected items.

    Args:
        clip_ids: List of timeline item unique IDs.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    targets, refused = track_items_by_ids(tl, clip_ids, track_type, track_index)
    if refused:
        return refused
    result = _write(tl, "CreateFusionClip", targets)
    return result if result["success"] else {"success": False, "error": "Failed to create Fusion clip"}


@mcp.tool()
def timeline_import_into(file_path: str, import_options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Import content into the current timeline from a file.

    Args:
        file_path: Path to the file to import (AAF, EDL, XML, etc.).
        import_options: Optional dict of import options.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "ImportIntoTimeline", file_path, *([import_options] if import_options else []))


@mcp.tool()
def timeline_export(file_path: str, export_type: str, export_subtype: str = "EXPORT_NONE",
                    overwrite: bool = False) -> Dict[str, Any]:
    """Export the current timeline to a file.

    Args:
        file_path: Output file path.
        export_type: Export type (e.g. 'EXPORT_AAF', 'EXPORT_EDL', 'EXPORT_FCP_7_XML', 'EXPORT_FCPXML_1_10', 'EXPORT_DRT', 'EXPORT_TEXT_CSV', 'EXPORT_TEXT_TAB', 'EXPORT_OTIO', 'EXPORT_ALE').
        export_subtype: Export subtype for AAF/EDL. Default: 'EXPORT_NONE'.
        overwrite: Replace an existing file. Default: False.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    # Map string constants to resolve constants
    try:
        # Fall back on the VALUE, not on hasattr: hasattr is a constant True
        # here, so a build without the constant used to hand Export a None
        # instead of the string name the fallback was written to pass through.
        etype = _api_constant(resolve, export_type, export_type)
        esub = _api_constant(resolve, export_subtype, export_subtype)
    except Exception:
        logger.debug("Could not resolve timeline export constants", exc_info=True)
        etype = export_type
        esub = export_subtype
    if "AAF" in str(export_type).upper():
        # An AAF can name media beside it by path, so Resolve gets the real one.
        file_path, refused = confined_output(file_path, field="file_path", overwrite=overwrite)
        if refused:
            return refused
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        result = bool(tl.Export(file_path, etype, esub)) and os.path.isfile(file_path)
    else:
        result, refused = native_export(
            file_path, lambda staged: tl.Export(staged, etype, esub), field="file_path", overwrite=overwrite)
    return refused or {"success": result, "file_path": file_path}


@mcp.tool()
@granular_destructive_op()
def timeline_insert_generator(generator_name: str, duration: Optional[int] = None) -> Dict[str, Any]:
    """Insert a generator into the timeline.

    Args:
        generator_name: Name of the generator to insert.
        duration: Not supported, and refused: Resolve inserts a generator at its default length.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    if duration:
        return {"success": False, "error": "duration cannot be set: Resolve inserts a generator at its default length. "
                                           "Nothing was inserted; call again without duration and trim the result."}
    return _write(tl, "InsertGeneratorIntoTimeline", generator_name)


@mcp.tool()
@granular_destructive_op()
def timeline_insert_fusion_generator(generator_name: str) -> Dict[str, Any]:
    """Insert a Fusion generator into the timeline.

    Args:
        generator_name: Name of the Fusion generator.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "InsertFusionGeneratorIntoTimeline", generator_name)


@mcp.tool()
@granular_destructive_op()
def timeline_insert_fusion_composition() -> Dict[str, Any]:
    """Insert a Fusion composition into the timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "InsertFusionCompositionIntoTimeline")


@mcp.tool()
@granular_destructive_op()
def timeline_insert_ofx_generator(generator_name: str) -> Dict[str, Any]:
    """Insert an OFX generator into the timeline.

    Args:
        generator_name: Name of the OFX generator.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "InsertOFXGeneratorIntoTimeline", generator_name)


@mcp.tool()
@granular_destructive_op()
def timeline_insert_title(title_name: str) -> Dict[str, Any]:
    """Insert a title into the timeline.

    Args:
        title_name: Name of the title to insert.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "InsertTitleIntoTimeline", title_name)


@mcp.tool()
@granular_destructive_op()
def timeline_insert_fusion_title(title_name: str) -> Dict[str, Any]:
    """Insert a Fusion title into the timeline.

    Args:
        title_name: Name of the Fusion title.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "InsertFusionTitleIntoTimeline", title_name)


@mcp.tool()
def timeline_grab_still() -> Dict[str, Any]:
    """Grab a still from the current frame of the timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    # Resolve opens the Color page for a still (19.1.3.7, from every page): put the user's back.
    with restoring_page(get_resolve(), what="GrabStill", moved_to=("color",)):
        return _write(tl, "GrabStill")


@mcp.tool()
def timeline_grab_all_stills(source: int = 1) -> Dict[str, Any]:
    """Grab one still of every clip on the current timeline into the current still album.

    Args:
        source: Which frame of each clip: 1 = first, 2 = middle. Default: 1.
    """
    if source not in (1, 2):
        return {"success": False, "error": "source must be 1 (first frame) or 2 (middle frame)"}
    _, tl, err = _get_timeline()
    if err:
        return err
    with restoring_page(get_resolve(), what="GrabAllStills", moved_to=("color",)):
        result = tl.GrabAllStills(source)
    return _unread({"success": bool(result), "count": len(result) if isinstance(result, list) else 0},
                   "GrabAllStills")


@mcp.tool()
def timeline_get_unique_id() -> Dict[str, Any]:
    """Get the unique ID of the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return {"unique_id": tl.GetUniqueId()}


@mcp.tool()
def timeline_create_subtitles_from_audio(
    language: str = "auto",
    preset: str = "default",
    chars_per_line: Optional[int] = None,
    line_break: Optional[str] = None,
    gap: Optional[int] = None,
) -> Dict[str, Any]:
    """Create subtitles from audio in the current timeline.

    Mirrors Timeline.CreateSubtitlesFromAudio({autoCaptionSettings}) per docs lines 718-761.

    Args:
        language: 'auto', 'danish', 'dutch', 'english', 'french', 'german', 'italian',
            'japanese', 'korean', 'mandarin_simplified', 'mandarin_traditional',
            'norwegian', 'portuguese', 'russian', 'spanish', 'swedish'. Default: 'auto'.
        preset: 'default', 'teletext', 'netflix'. Default: 'default'.
        chars_per_line: Integer 1-60. Resolve default is 42 (or 16 for Netflix preset).
        line_break: 'single' or 'double'. Default: 'single' on Resolve side.
        gap: Integer 0-10. Default: 0 on Resolve side.
    """
    r = get_resolve()
    if r is None:
        return {"error": "Not connected to DaVinci Resolve"}
    refused = studio_refusal(r, "Creating subtitles from audio")
    if refused:
        return {"success": False, "error": refused, "code": "STUDIO_ONLY"}
    _, _, err = _get_timeline()
    if err:
        return err
    _, settings_err = _build_subtitle_settings(
        r, language=language, preset=preset,
        chars_per_line=chars_per_line, line_break=line_break, gap=gap,
    )
    if settings_err:
        return settings_err
    named = {"language": language, "preset": preset, "chars_per_line": chars_per_line,
             "line_break": line_break, "gap": gap}
    return compound("timeline_ai", "create_subtitles",
                    {"settings": {key: value for key, value in named.items() if value is not None}})


# Explicit: the verb heuristic has no rule for "detect", and this one restructures
# the timeline by adding cuts. The compound server rates timeline_ai.detect_scene_cuts
# destructive; this is the same Resolve call, so it carries the same hint.
@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def timeline_detect_scene_cuts() -> Dict[str, Any]:
    """Detect scene cuts in the current timeline. DESTRUCTIVE — adds cuts to the timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "DetectSceneCuts")


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def timeline_convert_to_stereo() -> Dict[str, Any]:
    """Convert the current timeline to stereo."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "ConvertTimelineToStereo")


@mcp.tool()
def timeline_get_node_graph() -> Dict[str, Any]:
    """Get the node graph for the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    graph = tl.GetNodeGraph()
    if graph:
        return {"has_graph": True, "num_nodes": graph.GetNumNodes()}
    return {"has_graph": False}


@mcp.tool()
@granular_destructive_op()
def timeline_analyze_dolby_vision() -> Dict[str, Any]:
    """Analyze Dolby Vision for the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "AnalyzeDolbyVision")


@mcp.tool()
def timeline_get_current_video_item() -> Dict[str, Any]:
    """Get the current video item at the playhead."""
    _, tl, err = _get_timeline()
    if err:
        return err
    item = tl.GetCurrentVideoItem()
    if item:
        return {"name": item.GetName(), "unique_id": item.GetUniqueId(), "start": item.GetStart(), "end": item.GetEnd()}
    return {"item": None}


@mcp.tool()
def timeline_get_current_clip_thumbnail(width: int = 320, height: int = 180) -> Dict[str, Any]:
    """Get the thumbnail of the current clip: {image_width, image_height, format, data}.

    `data` is base64 of the raw pixels, as Resolve gives them.

    Switches to the Color page for the read (GetCurrentClipThumbnailImage only
    returns data there) and restores the previous page after.

    Args:
        width: Largest width to return. The image is shrunk to fit, never enlarged. Default: 320.
        height: Largest height to return. Default: 180.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    if width < 1 or height < 1:
        return {"success": False, "error": "width and height must be at least 1"}
    with screen_notes.collecting() as notes:
        with color_page_for_thumbnails(resolve) as on_color:
            result = tl.GetCurrentClipThumbnailImage()
    if result:
        return screen_notes.attach(
            {"success": True, "has_data": True, **fit_thumbnail(result, width, height)}, notes)
    return screen_notes.attach({
        "success": False,
        "error": (
            "No thumbnail available for the current clip"
            if on_color
            else "No thumbnail: GetCurrentClipThumbnailImage requires the "
            "Color page and automatic switching failed (headless or page locked)"
        ),
    }, notes)


@mcp.tool()
def timeline_get_media_pool_item() -> Dict[str, Any]:
    """Get the MediaPoolItem for the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    mpi = tl.GetMediaPoolItem()
    if mpi:
        return {"name": mpi.GetName(), "unique_id": mpi.GetUniqueId()}
    return {"media_pool_item": None}


@mcp.tool()
def timeline_get_mark_in_out() -> Dict[str, Any]:
    """Get mark in/out points for the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    result = tl.GetMarkInOut()
    return result if result else {}


@mcp.tool()
@granular_destructive_op()
def timeline_set_mark_in_out(mark_in: int, mark_out: int) -> Dict[str, Any]:
    """Set mark in/out points for the current timeline.

    Args:
        mark_in: Mark in frame number.
        mark_out: Mark out frame number.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetMarkInOut", mark_in, mark_out)


@mcp.tool()
@granular_destructive_op()
def timeline_clear_mark_in_out() -> Dict[str, Any]:
    """Clear mark in/out points for the current timeline."""
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "ClearMarkInOut")


@mcp.tool()
def create_timeline_from_clips(
    name: str,
    clip_ids: Optional[List[str]] = None,
    clip_infos: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Create a new timeline from specified media pool clips.

    Args:
        name: Name for the new timeline.
        clip_ids: Simple form — list of MediaPoolItem unique IDs to append end-to-end.
        clip_infos: Positioned form — list of dicts with keys clip_id (or
            media_pool_item_id), start_frame, end_frame, record_frame.
            record_frame is relative to the created timeline start frame by
            default; pass record_frame_mode="absolute" for raw Resolve values.
            Optional per row: track_index (1-based, default 1) and media_type
            (1 video, 2 audio). The new timeline gets the tracks the rows name,
            up to 32 of each type; a higher index is refused before anything
            is created.
        If both are None, uses the currently selected media pool clips.
    """
    project, mp, err = _get_mp()
    if err:
        return err
    if clip_infos is not None:
        if not isinstance(clip_infos, list) or not clip_infos:
            return {"error": "clip_infos must be a non-empty list"}
        root = mp.GetRootFolder()
        for i, ci in enumerate(clip_infos):
            _, row_err = _build_create_clip_info_dict(root, ci, i)
            if row_err:
                return row_err
        # Rows that name a track past the new timeline's would land on track 1
        # with success (issue #370): validate first, then add those tracks.
        needed_tracks, track_err = clip_info_tracks.needed_tracks(clip_infos)
        if track_err:
            return {"error": track_err, "code": "INVALID_TRACK_INDEX"}
        tl = mp.CreateEmptyTimeline(name)
        if not tl:
            return {"success": False, "error": "Failed to create timeline"}
        if project:
            # The appends below go to the CURRENT timeline, so this is a
            # precondition for the whole build, not a convenience.
            switched, switch_detail = switch_timeline(project, tl)
            if not switched:
                return {"success": False,
                        "error": describe_switch_failure(switch_detail,
                                                         "appending the clip_infos"),
                        "switch": switch_detail}
        ensure_err = clip_info_tracks.ensure_tracks(tl, needed_tracks)
        if ensure_err:
            return {"success": False,
                    "error": f"Timeline {name!r} was created but the tracks the clip_infos "
                             f"name could not be added: {ensure_err}",
                    "code": "ADD_TRACK_FAILED"}
        timeline_start = _timeline_start_frame(tl)
        built = []
        for i, ci in enumerate(clip_infos):
            append_ci = dict(ci)
            append_ci.setdefault("track_index", append_ci.get("trackIndex", 1))
            row, row_err = _build_append_clip_info_dict(
                root, append_ci, i, timeline_start, timeline=tl)
            if row_err:
                return row_err
            built.append(row)
        appended = mp.AppendToTimeline(built)
        placed = sum(1 for item in (appended or []) if item_id(item))
        if placed < len(built):
            return {"success": False, "timeline_name": tl.GetName(), "timeline_id": tl.GetUniqueId(),
                    "placed": placed, "requested": len(built),
                    "error": f"Timeline {name!r} was created, but only {placed} of {len(built)} clips were "
                             "placed. Delete it before trying again, or append what is missing to it."}
    elif clip_ids:
        root = mp.GetRootFolder()
        clips = []
        for cid in clip_ids:
            clip = _find_clip_by_id(root, cid)
            if clip:
                clips.append(clip)
            else:
                return {"error": f"Clip not found: {cid}"}
        tl = mp.CreateTimelineFromClips(name, clips)
    else:
        selected = mp.GetSelectedClips()
        if not selected:
            return {"error": "No clips specified and no clips selected in media pool"}
        tl = mp.CreateTimelineFromClips(name, selected)
    if tl:
        return {"success": True, "timeline_name": tl.GetName(), "timeline_id": tl.GetUniqueId()}
    return {"success": False, "error": "Failed to create timeline from clips"}


@mcp.tool()
@granular_destructive_op()
def set_timeline_setting(setting_name: str, setting_value: str) -> Dict[str, Any]:
    """Set a timeline setting value.

    Args:
        setting_name: Name of the timeline setting to set (e.g. 'useCustomSettings', 'timelineFrameRate',
                      'timelineResolutionWidth', 'timelineResolutionHeight', 'timelineOutputResolutionWidth',
                      'timelineOutputResolutionHeight', 'colorSpaceTimeline', 'colorSpaceOutput').
        setting_value: Value to set for the setting (string).
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    return _write(tl, "SetSetting", setting_name, setting_value, setting_name=setting_name, setting_value=setting_value)


@mcp.tool()
def get_selected_timeline_items() -> Dict[str, Any]:
    """Get the timeline items currently selected in the timeline (Resolve 21.0.4+).

    Calls Timeline.GetSelectedClips() on the current timeline. An empty list
    means nothing is selected — that is an answer, not a failure. (Distinct
    from get_selected_clips, which reads the Media Pool selection.)
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    missing = _requires_method(tl, "GetSelectedClips", "21.0.4")
    if missing:
        return missing
    items = tl.GetSelectedClips() or []
    summaries = []
    for item in items:
        entry = {}
        for getter, key in (("GetName", "name"), ("GetUniqueId", "unique_id"),
                            ("GetStart", "start"), ("GetEnd", "end")):
            method = getattr(item, getter, None)
            if callable(method):
                try:
                    entry[key] = method()
                except Exception:
                    pass
        summaries.append(entry)
    return {"count": len(summaries), "items": summaries}
