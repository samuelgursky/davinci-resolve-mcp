"""Media pool operations and MediaPool API tools."""

from src.granular.common import *  # noqa: F401,F403
from src.utils.timeline_imports import created_new, timeline_ids
from src.utils.multicam import build_multicam_setup_plan, project_frame_rate
from src.utils.clip_info_tracks import MAX_NEW_TIMELINE_TRACKS
from src.granular.compound import compound, counted
from src.granular.targets import folder_ids_by_names
from src.utils.resolve_writes import set_current_timeline, describe_switch_failure

resolve = ResolveProxy()


def _ensure_timeline_tracks_for_multicam(timeline, track_type: str, needed: int, audio_type: str = "stereo"):
    needed = max(0, int(needed or 0))
    added = 0
    if needed > MAX_NEW_TIMELINE_TRACKS:
        return {"success": False, "error": f"The angles need {needed} {track_type} tracks; "
                                           f"at most {MAX_NEW_TIMELINE_TRACKS} are added. No track was added."}
    try:
        current = int(timeline.GetTrackCount(track_type) or 0)
    except Exception as exc:
        return {"success": False, "error": f"GetTrackCount({track_type}) failed: {exc}"}
    while current < needed:
        try:
            if track_type == "audio":
                ok = timeline.AddTrack(track_type, {"audioType": audio_type})
            else:
                ok = timeline.AddTrack(track_type)
        except TypeError:
            ok = timeline.AddTrack(track_type)
        except Exception as exc:
            return {"success": False, "error": f"AddTrack({track_type}) failed: {exc}"}
        if not ok:
            return {"success": False, "error": f"AddTrack({track_type}) returned false at track {current + 1}"}
        before, current = current, int(timeline.GetTrackCount(track_type) or 0)
        if current <= before:
            return {"success": False, "error": f"AddTrack({track_type}) returned true but the timeline "
                                               f"still has {current} {track_type} tracks"}
        added += 1
    return {"success": True, "existing": current - added, "added": added, "count": current}


def _set_multicam_track_names(timeline, plan):
    results = []
    for angle in plan.get("angles") or []:
        angle_name = angle.get("angle_name") or f"Angle {angle.get('angle_index')}"
        video_track = angle.get("video_track_index")
        if video_track:
            try:
                results.append({
                    "track_type": "video",
                    "track_index": video_track,
                    "name": angle_name,
                    **_write(timeline, "SetTrackName", "video", int(video_track), str(angle_name)),
                })
            except Exception as exc:
                results.append({"track_type": "video", "track_index": video_track, "success": False, "error": str(exc)})
        audio_track = angle.get("audio_track_index")
        if audio_track:
            try:
                results.append({
                    "track_type": "audio",
                    "track_index": audio_track,
                    "name": angle_name,
                    **_write(timeline, "SetTrackName", "audio", int(audio_track), str(angle_name)),
                })
            except Exception as exc:
                results.append({"track_type": "audio", "track_index": audio_track, "success": False, "error": str(exc)})
    return results


def _appended_item_summary(item):
    try:
        item_id = item.GetUniqueId()
    except Exception:
        item_id = None
    try:
        name = item.GetName()
    except Exception:
        name = None
    return {"timeline_item_id": item_id, "name": name}


def _clips_from_ids(root, clip_ids, *, verb, distinct=False):
    """Resolve Media Pool clip unique IDs to clips, all or nothing. Returns (clips, error).

    The granular twin of src/server.py's _clips_from_ids. append_to_timeline,
    auto_sync_audio, delete_media_pool_clips and move_clips_to_folder used to drop
    every id that matched no clip and hand Resolve the rest, so a mixed batch acted
    on a subset and answered like a full one. Clips come back in request order;
    distinct=True collapses repeated ids, as the old set-based lookup did for
    delete and move.
    """
    if not isinstance(clip_ids, list) or not clip_ids:
        return None, {"success": False,
                      "error": "clip_ids must be a non-empty list of Media Pool clip unique IDs"}
    wanted = [str(cid) for cid in clip_ids]
    if distinct:
        wanted = list(dict.fromkeys(wanted))
    by_id = {c.GetUniqueId(): c for c in _find_clips_by_ids(root, set(wanted))}
    unresolved = [cid for cid in wanted if cid not in by_id]
    if unresolved:
        return None, {
            "success": False,
            "error": (f"Clip(s) not found: {', '.join(unresolved)}. {len(unresolved)} of "
                      f"{len(wanted)} clip_ids matched no clip anywhere in the Media Pool; "
                      f"nothing was {verb}. Pass only ids that still exist."),
            "unresolved_clip_ids": unresolved,
            "resolved_clip_ids": [cid for cid in wanted if cid in by_id],
        }
    return [by_id[cid] for cid in wanted], None


@mcp.resource("resolve://media-pool-clips")
def list_media_pool_clips() -> List[Dict[str, Any]]:
    """List all clips in the root folder of the media pool."""
    pm, current_project = get_current_project()
    if not current_project:
        return [{"error": "No project currently open"}]
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return [{"error": "Failed to get Media Pool"}]
    
    root_folder = media_pool.GetRootFolder()
    if not root_folder:
        return [{"error": "Failed to get root folder"}]
    
    clips = root_folder.GetClipList()
    if not clips:
        return [{"info": "No clips found in the root folder"}]
    
    # Return a simplified list with basic clip info
    result = []
    for clip in clips:
        result.append({
            "name": clip.GetName(),
            "duration": clip.GetClipProperty("Duration"),
            "fps": clip.GetClipProperty("FPS")
        })
    
    return result


@mcp.tool(annotations=EXTERNAL_WRITE_TOOL)
def import_media(
    paths: Optional[List[str]] = None,
    clip_infos: Optional[List[Dict[str, Any]]] = None,
    file_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Import media into the current project's media pool.

    Args:
        paths: Simple form — list of file or folder paths to import.
        clip_infos: Image-sequence form — list of dicts with keys FilePath
            (required), StartIndex, EndIndex. Mirrors
            MediaPool.ImportMedia([{clipInfo}, ...]). Each entry imports as
            one MediaPoolItem unless 'Show Individual Frames' is enabled.
            Example: [{"FilePath": "frame_%03d.dpx", "StartIndex": 1, "EndIndex": 100}]
        file_path: Single-path convenience for backward compatibility.
    """
    project, mp, err = _get_mp()
    if err:
        return err
    if clip_infos is not None:
        if not isinstance(clip_infos, list) or not clip_infos:
            return {"error": "clip_infos must be a non-empty list"}
        for i, ci in enumerate(clip_infos):
            if not isinstance(ci, dict):
                return {"error": f"clip_infos[{i}] must be an object"}
            if not ci.get("FilePath"):
                return {"error": f"clip_infos[{i}] requires FilePath"}
        result = mp.ImportMedia(clip_infos)
    else:
        path_list = paths if paths is not None else ([file_path] if file_path else None)
        if not path_list:
            return {"error": "Provide paths (list), clip_infos (image sequences), or file_path"}
        result = mp.ImportMedia(path_list)
    if not result:
        return {"success": False, "error": "Failed to import media"}
    return {
        "success": True,
        "imported": len(result),
        "clips": [{"name": c.GetName(), "id": c.GetUniqueId()} for c in result],
    }


@mcp.tool()
@granular_destructive_op()
def append_to_timeline(
    clip_ids: Optional[List[str]] = None,
    clip_infos: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Append clips to the current timeline.

    Mirrors MediaPool.AppendToTimeline per docs lines 219-221. Two forms:

    Args:
        clip_ids: Simple form — list of MediaPoolItem unique IDs to append in order.
            Every id must resolve: one that matches no clip fails the call and
            nothing is appended.
        clip_infos: Positioned form — list of dicts with keys clip_id (or
            media_pool_item_id), start_frame, end_frame, record_frame, track_index,
            and optional media_type (1=video only, 2=audio only). record_frame is
            relative to the current timeline start frame by default; pass
            record_frame_mode="absolute" for raw Resolve recordFrame values.
            Returns timeline_item_id per appended item.
            A MediaPoolItem whose Type is Subtitle is refused on Resolve 21.0+
            with code SUBTITLE_APPEND_CRASH. On Studio 21.1.2.10 and on free
            21.0.3.7 that clipInfo aborts Resolve (issue #335).
    """
    project, mp, err = _get_mp()
    if err:
        return err
    if clip_infos is not None:
        if not isinstance(clip_infos, list) or not clip_infos:
            return {"error": "clip_infos must be a non-empty list"}
        root = mp.GetRootFolder()
        current_timeline = project.GetCurrentTimeline() if project else None
        timeline_start = _timeline_start_frame(current_timeline)
        built = []
        for i, ci in enumerate(clip_infos):
            row, row_err = _build_append_clip_info_dict(
                root, ci, i, timeline_start, timeline=current_timeline)
            if row_err:
                return row_err
            built.append(row)
        result = mp.AppendToTimeline(built)
        if not result:
            return {"success": False, "error": "Failed to append clip_infos to timeline"}
        items_out = []
        for i, item in enumerate(result):
            if not item:
                return {"success": False, "error": f"Missing timeline item at index {i}"}
            try:
                item_id = item.GetUniqueId()
                name = item.GetName()
            except Exception as exc:
                return {"success": False, "error": f"Invalid timeline item at index {i}: {exc}"}
            if not item_id:
                return {"success": False, "error": f"Missing timeline item id at index {i}"}
            items_out.append({"timeline_item_id": item_id, "name": name})
        return {"success": True, "count": len(items_out), "items": items_out}
    if not clip_ids:
        return {"error": "Provide clip_ids (simple) or clip_infos (positioned)"}
    clips, clips_err = _clips_from_ids(mp.GetRootFolder(), clip_ids, verb="appended")
    if clips_err:
        return clips_err
    result = mp.AppendToTimeline(clips)
    if not result:
        return {"success": False, "error": "Failed to append clip_ids to timeline"}
    return {"success": True, "count": len(result)}


@mcp.tool()
@granular_destructive_op()
def setup_multicam_timeline(
    name: str = "Multicam Setup",
    clip_ids: Optional[List[str]] = None,
    angles: Optional[List[Dict[str, Any]]] = None,
    sync_mode: str = "stack_start",
    include_audio: bool = False,
    audio_track_mode: str = "matching",
    start_timecode: Optional[str] = None,
    timeline_start_timecode: Optional[str] = None,
    record_frame_start: int = 0,
    frame_rate: Optional[Any] = None,
    audio_type: str = "stereo",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Create a stacked multicam prep timeline from Media Pool clips.

    This does not create a native Resolve multicam clip because the public
    scripting API does not expose native multicam creation. It creates a prep
    timeline with one angle per video track and optional matching audio tracks.

    Args:
        name: Name for the setup timeline.
        clip_ids: Simple list of MediaPoolItem unique IDs, one per angle.
        angles: Detailed angle rows with clip_id, optional angle_name,
            start_frame/end_frame, record_frame, source_timecode, track_index,
            record_offset (timeline frames) or record_offset_seconds (a time;
            use this when the clips have different frame rates).
        sync_mode: 'stack_start', 'record_frame', or 'source_timecode'.
        include_audio: Also append audio-only rows.
        audio_track_mode: 'matching' for per-angle audio tracks, or 'first'.
        start_timecode: Optional timeline start timecode to set after creation.
        timeline_start_timecode: Base timecode for source_timecode sync math.
        record_frame_start: Timeline-relative start frame for stack_start mode.
        frame_rate: Fallback frame rate for duration/timecode parsing.
        audio_type: Resolve audio track type when tracks must be added.
        dry_run: Return the plan without creating a timeline.
    """
    project, mp, err = _get_mp()
    if err:
        return err
    root = mp.GetRootFolder()
    params = {
        "name": name,
        "clip_ids": clip_ids,
        "angles": angles,
        "sync_mode": sync_mode,
        "include_audio": include_audio,
        "audio_track_mode": audio_track_mode,
        "start_timecode": start_timecode,
        "timeline_start_timecode": timeline_start_timecode,
        "record_frame_start": record_frame_start,
        "frame_rate": frame_rate,
        "timeline_frame_rate": project_frame_rate(project),
        "audio_type": audio_type,
        "dry_run": dry_run,
    }
    plan, plan_err = build_multicam_setup_plan(root, params, _find_clip_by_id)
    if plan_err:
        return plan_err
    if dry_run:
        return {
            **plan,
            "dry_run": True,
            "would_create_timeline": True,
            "would_append": len(plan.get("append_rows") or []),
        }

    timeline = mp.CreateEmptyTimeline(plan["name"])
    if not timeline:
        return {"error": f"Failed to create multicam setup timeline: {plan['name']}"}
    switched, switch_detail = set_current_timeline(project, timeline)
    if not switched:
        return {"error": describe_switch_failure(switch_detail, "stacking the angles"),
                "switch": switch_detail}
    start_timecode_set = None
    if plan.get("start_timecode"):
        # A refused start timecode leaves the timeline at 01:00:00:00 while every
        # recordFrame below was computed against the requested one, so the whole
        # stack lands at the wrong absolute time. Reported, not swallowed.
        try:
            start_timecode_set = _write(timeline, "SetStartTimecode", plan["start_timecode"])["success"]
        except Exception as exc:
            return {"error": f"SetStartTimecode('{plan['start_timecode']}') raised: {exc}"}
        if not start_timecode_set:
            return {"error": f"SetStartTimecode('{plan['start_timecode']}') did not take; "
                             f"the angle stack would land at the wrong absolute time"}

    video_tracks = _ensure_timeline_tracks_for_multicam(timeline, "video", plan.get("max_video_track", 0))
    if not video_tracks.get("success"):
        return video_tracks
    audio_tracks = _ensure_timeline_tracks_for_multicam(
        timeline,
        "audio",
        plan.get("max_audio_track", 0),
        audio_type=audio_type,
    )
    if not audio_tracks.get("success"):
        return audio_tracks
    track_names = _set_multicam_track_names(timeline, plan)

    timeline_start = _timeline_start_frame(timeline)
    append_rows = plan.get("append_rows") or []
    append_infos = []
    for index, row in enumerate(append_rows):
        clip_info, clip_err = _build_append_clip_info_dict(
            root, row, index, timeline_start, timeline=timeline)
        if clip_err:
            return clip_err
        append_infos.append(clip_info)
    appended = mp.AppendToTimeline(append_infos)
    if not appended:
        return {"error": "AppendToTimeline returned no items for multicam setup"}

    items = []
    for index, item in enumerate(appended):
        summary = _appended_item_summary(item)
        summary["setup_row"] = append_rows[index]
        items.append(summary)
    return {
        **plan,
        "dry_run": False,
        "timeline_name": timeline.GetName(),
        "timeline_id": timeline.GetUniqueId(),
        "items": items,
        "track_setup": {"video": video_tracks, "audio": audio_tracks, "names": track_names},
    }


@mcp.tool()
@granular_destructive_op()
def auto_sync_audio(
    clip_ids: List[str],
    sync_mode: Optional[str] = None,
    channel_number: Optional[Any] = None,
    retain_embedded_audio: Optional[bool] = None,
    retain_video_metadata: Optional[bool] = None,
) -> Dict[str, Any]:
    """Sync audio across multiple clips.

    Mirrors MediaPool.AutoSyncAudio([items], {audioSyncSettings}) per docs lines 600-614.

    Args:
        clip_ids: List of MediaPoolItem unique IDs to sync. Every id must resolve:
            one that matches no clip fails the call and nothing is synced.
        sync_mode: 'waveform' or 'timecode' (default on Resolve side: 'timecode').
        channel_number: int >= 1 for channel offset, or 'automatic' (-1) / 'mix' (-2).
            Only used in waveform mode.
        retain_embedded_audio: keep clip's embedded audio after sync.
        retain_video_metadata: keep video clip's metadata after sync.
    """
    r = get_resolve()
    if r is None:
        return {"error": "Not connected to DaVinci Resolve"}
    _, mp, err = _get_mp()
    if err:
        return err
    if not clip_ids:
        return {"error": "clip_ids must be a non-empty list"}
    clips, clips_err = _clips_from_ids(mp.GetRootFolder(), clip_ids, verb="synced")
    if clips_err:
        return clips_err
    settings, settings_err = _build_audio_sync_settings(
        r, sync_mode=sync_mode, channel_number=channel_number,
        retain_embedded_audio=retain_embedded_audio,
        retain_video_metadata=retain_video_metadata,
    )
    if settings_err:
        return settings_err
    return _write(mp, "AutoSyncAudio", clips, settings)


@mcp.tool()
def add_subfolder(folder_name: str) -> Dict[str, Any]:
    """Create a new subfolder in the current Media Pool folder.

    Args:
        folder_name: Name of the subfolder to create.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    current = mp.GetCurrentFolder()
    if not current:
        return {"error": "Failed to get the current Media Pool folder"}
    folder = mp.AddSubFolder(current, folder_name)
    if folder:
        return {"success": True, "folder_name": folder.GetName(), "unique_id": folder.GetUniqueId()}
    return {"success": False, "error": f"Failed to create subfolder '{folder_name}'"}


@mcp.tool()
def refresh_media_pool_folders() -> Dict[str, Any]:
    """Refresh all folders in the Media Pool."""
    _, mp, err = _get_mp()
    if err:
        return err
    return _write(mp, "RefreshFolders")


@mcp.tool()
def import_timeline_from_file(file_path: str, import_options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Import a timeline from a file (AAF, EDL, XML, FCPXML, DRT, ADL, OTIO).

    Args:
        file_path: Absolute path to the timeline file.
        import_options: Optional dict of import options.

    `created_new` is false when Resolve handed back a timeline that was already
    in the project, and null when that could not be told.
    """
    project, mp, err = _get_mp()
    if err:
        return err
    before = timeline_ids(project)
    if import_options:
        tl = mp.ImportTimelineFromFile(file_path, import_options)
    else:
        tl = mp.ImportTimelineFromFile(file_path)
    if tl:
        return {"success": True, "timeline_name": tl.GetName(), "unique_id": tl.GetUniqueId(),
                "created_new": created_new(tl, before)}
    return {"success": False, "error": f"Failed to import timeline from '{file_path}'"}


@mcp.tool()
@granular_destructive_op()
def delete_timelines_by_id(timeline_ids: List[str], confirm_token: Optional[str] = None) -> Dict[str, Any]:
    """Delete timelines by their unique IDs.

    Args:
        timeline_ids: List of timeline unique IDs to delete. Every id must resolve: one
            that matches no timeline fails the call and nothing is deleted.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    return counted(compound("media_pool", "delete_timelines", {"timeline_ids": timeline_ids}, confirm_token),
                   "deleted_count", len(set(timeline_ids)))


@mcp.tool()
@granular_destructive_op()
def set_current_media_pool_folder(folder_path: str) -> Dict[str, Any]:
    """Navigate to a specific folder in the Media Pool.

    Args:
        folder_path: Folder path using '/' separators from root (e.g. 'Master/Footage').
    """
    _, mp, err = _get_mp()
    if err:
        return err
    target = _navigate_to_folder(mp, folder_path)
    if not target:
        return {"error": f"Folder '{folder_path}' not found"}
    return _write(mp, "SetCurrentFolder", target, folder=target.GetName())


@mcp.tool()
@granular_destructive_op()
def delete_media_pool_clips(clip_ids: List[str], confirm_token: Optional[str] = None) -> Dict[str, Any]:
    """Delete clips from the Media Pool by their unique IDs.

    Args:
        clip_ids: List of clip unique IDs to delete. Every id must resolve: one
            that matches no clip fails the call and nothing is deleted.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    clips, clips_err = _clips_from_ids(mp.GetRootFolder(), clip_ids, verb="deleted", distinct=True)
    if clips_err:
        return clips_err
    return counted(compound("media_pool", "delete_clips", {"clip_ids": [c.GetUniqueId() for c in clips]}, confirm_token),
                   "deleted_count", len(clips))


@mcp.tool()
def import_folder_from_file(file_path: str) -> Dict[str, Any]:
    """Import a Media Pool folder structure from a file.

    Args:
        file_path: Absolute path to the file.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    return _write(mp, "ImportFolderFromFile", file_path, file_path=file_path)


@mcp.tool()
@granular_destructive_op()
def delete_media_pool_folders(folder_names: List[str], confirm_token: Optional[str] = None) -> Dict[str, Any]:
    """Delete Media Pool folders and every clip in them.

    Args:
        folder_names: Folder names, or paths from Master (e.g. 'Master/Day 1/Cam A'). Searched in
            the whole Media Pool. A name that matches no folder, or more than one, fails the
            call and nothing is changed.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    ids, refused = folder_ids_by_names(mp, folder_names)
    if refused:
        return refused
    return counted(compound("media_pool", "delete_folders", {"folder_ids": ids}, confirm_token),
                   "deleted_count", len(ids))


@mcp.tool()
def move_clips_to_folder(clip_ids: List[str], target_folder_path: str) -> Dict[str, Any]:
    """Move clips to a different Media Pool folder.

    Args:
        clip_ids: List of clip unique IDs to move. Every id must resolve: one
            that matches no clip fails the call and nothing is moved.
        target_folder_path: Path to target folder (e.g. 'Master/Footage').
    """
    _, mp, err = _get_mp()
    if err:
        return err
    clips, clips_err = _clips_from_ids(mp.GetRootFolder(), clip_ids, verb="moved", distinct=True)
    if clips_err:
        return clips_err
    target = _navigate_to_folder(mp, target_folder_path)
    if not target:
        return {"error": f"Target folder '{target_folder_path}' not found"}
    result = _write(mp, "MoveClips", clips, target)
    return {**result, "moved_count": len(clips) if result["success"] else 0}


@mcp.tool()
def move_media_pool_folders(folder_names: List[str], target_folder_path: str) -> Dict[str, Any]:
    """Move folders to a different Media Pool location.

    Args:
        folder_names: Folder names, or paths from Master (e.g. 'Master/Day 1/Cam A'). Searched in
            the whole Media Pool. A name that matches no folder, or more than one, fails the
            call and nothing is changed.
        target_folder_path: Path to target folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    ids, refused = folder_ids_by_names(mp, folder_names)
    if refused:
        return refused
    return counted(compound("media_pool", "move_folders", {"folder_ids": ids, "target_path": target_folder_path}),
                   "moved_count", len(ids))


@mcp.tool()
def get_clip_matte_list(clip_id: str) -> Dict[str, Any]:
    """Get list of clip mattes for a MediaPoolItem.

    Args:
        clip_id: Unique ID of the clip.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    clip = _find_clip_by_id(mp.GetRootFolder(), clip_id)
    if not clip:
        return {"error": f"Clip with ID {clip_id} not found"}
    mattes = mp.GetClipMatteList(clip)
    return {"clip_id": clip_id, "mattes": mattes if mattes else []}


@mcp.tool()
def get_timeline_matte_list(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the timeline mattes in the Media Pool folder that is open in Resolve.

    Resolve keeps timeline mattes per folder, not per timeline item.

    Args:
        item_index, track_type, track_index: Ignored; kept so older callers still work.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder = mp.GetCurrentFolder()
    if not folder:
        return {"error": "Failed to get the current Media Pool folder"}
    mattes = mp.GetTimelineMatteList(folder) or []
    return {"folder": folder.GetName(),
            "mattes": [{"name": m.GetName(), "unique_id": m.GetUniqueId()} for m in mattes]}


@mcp.tool()
@granular_destructive_op()
def delete_clip_mattes(clip_id: str, matte_paths: List[str]) -> Dict[str, Any]:
    """Delete clip mattes from a MediaPoolItem.

    Args:
        clip_id: Unique ID of the clip.
        matte_paths: List of matte file paths to delete.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    clip = _find_clip_by_id(mp.GetRootFolder(), clip_id)
    if not clip:
        return {"error": f"Clip with ID {clip_id} not found"}
    return _write(mp, "DeleteClipMattes", clip, matte_paths)


@mcp.tool()
def export_media_pool_metadata(file_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export metadata of every clip in the Media Pool to a CSV file.

    Args:
        file_path: Absolute path for the exported CSV file.
        overwrite: Replace an existing file. Default: False.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    result, refused = native_export(file_path, mp.ExportMetadata, field="file_path", overwrite=overwrite)
    return refused or {"success": result, "file_path": file_path}


@mcp.tool()
def get_media_pool_unique_id() -> Dict[str, Any]:
    """Get the unique ID of the Media Pool."""
    _, mp, err = _get_mp()
    if err:
        return err
    return {"unique_id": mp.GetUniqueId()}


@mcp.tool()
def create_stereo_clip(left_clip_id: str, right_clip_id: str) -> Dict[str, Any]:
    """Create a stereo clip from left and right eye clips.

    Args:
        left_clip_id: Unique ID of the left eye clip.
        right_clip_id: Unique ID of the right eye clip.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    root = mp.GetRootFolder()
    left = _find_clip_by_id(root, left_clip_id)
    right = _find_clip_by_id(root, right_clip_id)
    if not left:
        return {"error": f"Left clip {left_clip_id} not found"}
    if not right:
        return {"error": f"Right clip {right_clip_id} not found"}
    return _write(mp, "CreateStereoClip", left, right)


@mcp.tool()
def get_selected_clips() -> Dict[str, Any]:
    """Get currently selected clips in the Media Pool."""
    _, mp, err = _get_mp()
    if err:
        return err
    clips = mp.GetSelectedClips()
    if clips:
        result = []
        for clip in clips:
            try:
                result.append({"name": clip.GetName(), "unique_id": clip.GetUniqueId()})
            except Exception:
                logger.debug("Could not read selected clip identity", exc_info=True)
                result.append({"name": "Unknown"})
        return {"selected_clips": result}
    return {"selected_clips": []}


@mcp.tool()
@granular_destructive_op()
def set_selected_clip(clip_id: str) -> Dict[str, Any]:
    """Set a clip as selected in the Media Pool.

    Args:
        clip_id: Unique ID of the clip to select.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    clip = _find_clip_by_id(mp.GetRootFolder(), clip_id)
    if not clip:
        return {"error": f"Clip {clip_id} not found"}
    return _write(mp, "SetSelectedClip", clip)
