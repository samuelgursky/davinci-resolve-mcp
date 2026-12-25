"""Inspect a native multicam and build a separate candidate after a Start TC change.

Only untrimmed angles with verified frame and audio mappings are eligible.
No caller-controlled paths are opened. The private snapshot stays local.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import dataclass

from src.utils import frame_math
from src.utils.multicam_timing import clock, day_frames, marker_frames, rate
from src.utils.multicam_snapshot import snapshot
from src.utils.resolve211_multicam import normalize_options

logger = logging.getLogger("resolve-mcp.multicam-recovery")

REBUILD_LOCK = threading.Lock()
SYNC_MARKER = {"color": "Blue", "name": "Multicam sync", "note": "", "duration": 1}
LAYOUT_NOTE = "Multicam export layout verified on DaVinci Resolve Studio 21.2.2.9 for Windows."


class Refusal(ValueError):
    """Only authored, path-free preconditions cross the MCP boundary."""


def _require(condition, message):
    if not condition:
        raise Refusal(message)


def _identity(obj):
    key = obj.GetUniqueId()
    _require(isinstance(key, str) and key, "Resolve did not identify a project, bin or clip.")
    return key


def _pool(mp):
    """A missing bin or an ambiguous source must not become a unique path match."""
    clips, parents, clip_bins = {}, {}, {}
    pending = [(mp.GetRootFolder(), None)]
    while pending:
        folder, parent = pending.pop()
        key = _identity(folder)
        stale = getattr(folder, "GetIsFolderStale", None)
        if callable(stale):
            _require(stale() is False, "Refresh the Media Pool bins and try again.")
        _require(key not in parents, "Duplicate bin identity in the Media Pool.")
        parents[key] = parent
        children, members = folder.GetSubFolderList(), folder.GetClipList()
        _require(isinstance(children, (list, tuple)) and isinstance(members, (list, tuple)),
                 "Resolve did not list the whole Media Pool.")
        pending.extend((child, key) for child in children)
        for clip in members:
            cid = _identity(clip)
            _require(cid not in clips, "Duplicate Media Pool clip identity.")
            clips[cid] = clip
            clip_bins[cid] = key
    return clips, parents, clip_bins


def _number(value):
    try:
        return int(str(value))
    except ValueError:
        return None


def _frames(meta, fps):
    if meta.get("Type") != "Audio":
        return _number(meta.get("Frames"))
    # Resolve leaves Frames blank on standalone WAVs. Their import-time
    # clock can differ from either the current project or the multicam.
    start = clock(meta.get("Start TC"), fps)
    end = clock(meta.get("End TC"), fps)
    if start is None or end is None or (";" in meta["Start TC"]) != (";" in meta["End TC"]):
        return None
    return end - start


def _mapping(clip):
    try:
        mapping = clip.GetAudioMapping()
    except Exception:
        logging.getLogger(__name__).exception("Resolve could not read the multicam audio mapping.")
        return {}
    try:
        if isinstance(mapping, str):
            mapping = json.loads(mapping)
        if isinstance(mapping, dict) and mapping.get("linked_audio") == {}:
            return mapping
    except ValueError:
        pass
    return {}


def _silent_output(mapping):
    # Resolve supplies an empty adaptive stereo bus even for silent video.
    return (mapping.get("embedded_audio_channels") == 2 and
            mapping.get("track_mapping") == {
                "1": {"channel_idx": [1, 2], "mute": False, "type": "adaptive_2"}})


def _channels(mapping, meta):
    """Recognize a single, unmixed embedded mono/stereo track. Never expose linked paths."""
    channels = _number(meta.get("Audio Ch"))
    if mapping.get("embedded_audio_channels") != channels:
        return None
    if meta.get("Type") == "Video":
        return 0 if channels == 0 and mapping.get("track_mapping") == {} else None
    if channels not in (1, 2) or _number(meta.get("Sample Rate")) != 48000:
        return None
    track = {"channel_idx": list(range(1, channels + 1)), "mute": False,
             "type": "mono" if channels == 1 else "stereo"}
    return channels if mapping.get("track_mapping") == {"1": track} else None


def _segment(entry, clips, by_path, timeline_fps):
    ref, path = entry["source_id"], entry["media_path"]
    candidates = by_path.get(path, []) if not ref else []
    candidate = candidates[0] if len(candidates) == 1 else None
    source = clips.get(ref or candidate)
    fps = entry["fps"]
    result = {"source_id": ref, "candidate_id": candidate, "start": entry["start"],
              "duration": entry["duration"], "status": "unresolved", "fps": fps, "frames": entry["frames"]}
    if source is None:
        if len(candidates) > 1:
            result["status"] = "ambiguous_path"
        return result, None
    meta = source.GetClipProperty()
    if not meta or not path or meta.get("File Path") != path:
        result["status"] = "source_mismatch"
        return result, None
    result.update(source_name=source.GetName(), source_start_tc=meta.get("Start TC"),
                  kind=meta.get("Type"), channels=_channels(_mapping(source), meta))
    if meta.get("Online Status") != "Online":
        result["status"] = "source_unavailable"
        return result, None
    # Source time is in seconds at the actual rate. Starts and durations in
    # the exported track count frames of the multicam, not of the camera.
    first = clock(meta.get("Start TC"), meta.get("FPS"))
    stamp = entry["media_start"]
    frames = entry["frames"]
    if not (fps and timeline_fps and entry["untrimmed"] and frames
            and meta.get("Type") in ("Video", "Video + Audio", "Audio")
            and rate(meta.get("FPS")) == fps and _frames(meta, fps) == frames
            and entry["duration"] == frame_math.timeline_length(frames, fps, timeline_fps)
            and first is not None and stamp is not None and 0 <= stamp < 86400 * 1.001):
        result["status"] = "unverified_layout"
        return result, None
    exact = stamp * frame_math.rate_fraction(fps)
    recorded = round(exact)
    if (abs(exact - recorded) > 1e-5
            or first + frames > day_frames(fps, ";" in meta["Start TC"])
            or recorded + frames > day_frames(fps, entry["drop_frame"])):
        result["status"] = "unverified_clock"
        return result, None
    result["recorded_start_frame"] = recorded
    result["recorded_drop_frame"] = entry["drop_frame"]
    shift = abs(recorded - first)
    if not shift and entry["drop_frame"] != (";" in meta["Start TC"]):
        result["status"] = "unverified_clock"
        return result, None
    if 0 < shift < frames:
        result["status"] = "partial_overlap"
        return result, None
    if not ref:
        result["status"] = "detached"
    elif not shift:
        result["status"] = "range_matches"
    else:
        result["status"] = "outside_source_range"
    return result, source


def _key(part):
    return part["source_id"] or part["candidate_id"]


def _position(part):
    return (_key(part), part["start"], part["duration"], part["fps"], part["frames"])


def _inputs(angles):
    """Preserve angle order. A reference recorder can appear on every camera."""
    ordered = {}
    for kind in ("segments", "audio"):
        for angle in angles:
            for part in angle[kind]:
                ordered.setdefault(_key(part), part)
    return list(ordered.values())


def _audio_properties(meta):
    # Silent outputs can omit these fields. Bind what Resolve actually reported.
    return [meta.get("Audio Ch"), meta.get("Sample Rate")]


def _audio_mode(rows, meta, output, fps):
    """Infer only the two unambiguous layouts. Never try ALL as a fallback."""
    videos = [a["segments"][0] for a in rows if a["segments"]]
    sounds = [a["audio"][0] for a in rows if a["audio"]]
    if not sounds:
        return "silent" if all(v["channels"] == 0 for v in videos) and _silent_output(output) else None
    channels = _channels(output, meta)
    if not channels or {s["channel_layout"] for s in sounds} != {("mono" if channels == 1 else "stereo")}:
        return None
    if any(s["channels"] != channels or s["fps"] != fps or
                           s["track_type"] != str(256 + channels) or s["track_flags"] != "0"
                           or s["flags"] != "0" or s["media_track"] != "0" or not s["channel_layout"]
                           for s in sounds):
        return None
    # Audio on the matching camera, or one standalone sound angle following
    # silent cameras. Audio-only inputs must follow all video inputs.
    def recording(s):
        return (_position(s), s["recorded_start_frame"], s["recorded_drop_frame"])

    if all(a["segments"] and (
            (not a["audio"] and a["segments"][0]["channels"] == 0) or
            (a["audio"] and recording(a["segments"][0]) == recording(a["audio"][0]))
    ) for a in rows):
        return "source"
    if not all(v["channels"] == 0 for v in videos):
        return None
    if len(sounds) == 1 and rows[-1]["audio"] and not rows[-1]["segments"] and sounds[0]["kind"] == "Audio":
        return "source"
    # One external recorder routed identically to every camera.
    if (len(sounds) == len(videos) == len(rows) and sounds[0]["kind"] == "Audio"
            and len({recording(s) for s in sounds}) == 1):
        return "reference"
    return None


@dataclass
class Plan:
    preview: dict
    sources: list
    binding: dict


def inspect(pm, project, clip_id, base):
    """Return observations without claiming that a matching range proves playback."""
    mp = project.GetMediaPool()
    clips, parents, clip_bins = _pool(mp)
    target = clips.get(clip_id)
    _require(target and target.GetClipProperty("Type") == "Multicam", "Choose a native multicam clip.")
    angles = snapshot(pm, project, clip_id, base)
    # Only scan paths if an angle has lost its reference. Never fall back to
    # a display name or choose between two imports of the same file.
    missing = {s["media_path"] for t in angles for s in t["segments"] + t["audio"]
               if not s["source_id"] and s["media_path"]}
    by_path = {}
    if missing:
        for key, item in clips.items():
            path = item.GetClipProperty("File Path")
            if path in missing:
                by_path.setdefault(path, []).append(key)

    rows, blockers, verified_paths = [], [], {}
    rate_label = target.GetClipProperty("FPS")
    fps = rate(rate_label)
    tc = target.GetClipProperty("Start TC")
    if not fps or not isinstance(tc, str) or any(t["timeline_fps"] != fps or
                                                t["timeline_drop"] != (";" in tc) for t in angles):
        blockers.append("The multicam rate is unsupported or inconsistent.")
    for t in angles:
        angle = {"index": t["index"], "name": t["name"], "segments": [], "audio": []}
        for kind in ("segments", "audio"):
            for entry in t[kind]:
                part, source = _segment(entry, clips, by_path, fps)
                if source is None:
                    blockers.append("Check source identities, time ranges, frame rates and channel mappings.")
                elif part["channels"] is None:
                    blockers.append("A source audio mapping is unavailable or unsupported.")
                else:
                    # Bind the path just matched against the export. A later read can
                    # already describe another file if the source was relinked.
                    path = entry["media_path"]
                    if verified_paths.setdefault(_key(part), path) != path:
                        blockers.append("One source refers to different files in the export.")
                if kind == "audio":
                    for field in ("track_type", "track_flags", "media_track", "flags", "channel_layout"):
                        part[field] = entry[field]
                angle[kind].append(part)
        if (len(t["segments"]) > 1 or len(t["audio"]) > 1 or not (t["segments"] or t["audio"])):
            blockers.append("Each angle needs one complete source without gaps or separate cuts.")
        rows.append(angle)
    videos = [s for a in rows for s in a["segments"]]
    if len(videos) < 2 or len({_key(s) for s in videos}) != len(videos):
        blockers.append("Need at least two distinct video sources.")
    if any(s.get("kind") == "Audio" for s in videos):
        blockers.append("A video angle points to an audio-only source.")
    output = _mapping(target)
    if not output:
        blockers.append("The multicam output audio mapping is unavailable or unsupported.")
    output_meta = target.GetClipProperty() if not blockers else {}
    if not blockers and (not isinstance(output_meta, dict) or output_meta.get("Type") != "Multicam" or
                         any(not output_meta.get(key) for key in ("FPS", "Frames", "Start TC"))):
        output_meta = {}
        blockers.append("The multicam output properties could not be read.")
    mode = None if blockers else _audio_mode(rows, output_meta, output, fps)
    if not mode and not blockers:
        blockers.append("The original audio routing is not a verified mono/stereo source or reference layout.")
    length = _number(target.GetClipProperty("Frames"))
    entries = _inputs(rows)
    if not blockers:
        origin = min(s["start"] for s in entries)
        last = max(s["start"] + s["duration"] for s in entries)
        markers = marker_frames(entries, fps)
        if clock(tc, rate_label) != origin or last - origin != length or last > day_frames(fps, ";" in tc):
            blockers.append("The angle extents do not match the multicam timecode and length.")
        elif not markers:
            blockers.append("No exact sync frame safely inside every source.")
        else:
            for part, frame in zip(entries, markers):
                part["marker_frame"] = frame
    sources = [clips[_key(s)] for s in entries] if not blockers else []
    report = {"clip_id": clip_id, "name": target.GetName(), "start_tc": tc, "frames": length,
              "fps": fps, "audio_mode": mode, "input_ids": [_key(s) for s in entries],
              "evidence": "Project export compared with the current Media Pool. Save first. "
                          f"A matching range alone does not verify playback. {LAYOUT_NOTE}",
              "angles": rows, "blockers": list(dict.fromkeys(blockers)), "sync_mode": None}
    # The same IDs can point at different files after a relink.
    binding = {"project": _identity(project), "report": report,
               "output": output, "audio_properties": _audio_properties(output_meta),
               "parents": parents, "clip_bins": clip_bins,
               "paths": [verified_paths[_identity(c)] for c in sources]}
    return Plan(report, sources, binding)


def _clear_bounds(clip):
    marks = clip.GetMarkInOut()
    return isinstance(marks, dict) and all(v == {} for v in marks.values())


def _unmarked(clip):
    return clip.GetMarkers() == {} and _clear_bounds(clip)


def _named(clips, name):
    return {key for key, c in clips.items() if c.GetName().strip().casefold() == name.strip().casefold()}


def prepare(pm, project, clip_id, base, name, source_ids):
    plan = inspect(pm, project, clip_id, base)
    preview = plan.preview
    _require(not preview["blockers"], " ".join(preview["blockers"]))
    rows = [s for t in preview["angles"] for s in t["segments"] + t["audio"]]
    ids = [_identity(c) for c in plan.sources]
    _require(any(s["status"] != "range_matches" for s in rows),
             "No detached or out-of-range angles found. No copy was made.")
    if source_ids is not None or any(s["candidate_id"] for s in rows):
        _require(ids == source_ids,
                 "Confirm every source in angle order with source_ids. A file path alone is only a candidate.")
    _require(all(callable(getattr(c, method, None)) for c in plan.sources
                 for method in ("AddMarker", "DeleteMarkerByCustomData")),
             "This Resolve build cannot add and safely remove sync markers.")
    _require(all(_unmarked(c) for c in plan.sources),
             "An angle has existing markers, in/out marks or unreadable marks. Leave those intact.")
    if name is None:
        name = preview["name"] + " (rebuilt)"
    _require(isinstance(name, str) and name.strip() and name.isprintable(), "Give the copy a valid name.")
    mp = project.GetMediaPool()
    folder = mp.GetCurrentFolder()
    existing, parents, clip_bins = _pool(mp)
    _require(parents == plan.binding["parents"] and clip_bins == plan.binding["clip_bins"],
             "The Media Pool changed during inspection. Inspect the current clips again.")
    _require(not _named(existing, name),
             "That name is already in the Media Pool. Inspect the existing copy before trying again.")
    preview.update(copy_name=name.strip(), folder=folder.GetName(),
                   warning="Creates a separate multicam from the original sources using temporary sync markers. "
                           "It does not replace existing cuts or copy grades, effects or angle switches.")
    plan.binding["folder"] = _identity(folder)
    _require(plan.binding["folder"] in parents, "The destination bin is not in the current Media Pool.")
    return plan


def _layout(report):
    return [(t["index"], kind, _position(s), s["channels"], s.get("media_track"), s.get("channel_layout"))
            for t in report["angles"] for kind in ("segments", "audio") for s in t[kind]]


def _check_context(pm, project, plan):
    _require(_identity(pm.GetCurrentProject()) == plan.binding["project"] and
             _identity(project.GetMediaPool().GetCurrentFolder()) == plan.binding["folder"],
             "The current project or destination bin changed.")


def _check_multicam(clips, plan):
    before = plan.preview
    clip = clips.get(before["clip_id"])
    _require(clip and _identity(clip) == before["clip_id"] and clip.GetName() == before["name"],
             "A multicam changed identity or name during the rebuild.")
    meta = clip.GetClipProperty()
    _require(meta.get("Type") == "Multicam" and meta.get("Start TC") == before["start_tc"]
             and rate(meta.get("FPS")) == before["fps"]
             and clock(before["start_tc"], meta.get("FPS")) is not None
             and _number(meta.get("Frames")) == before["frames"]
             and _mapping(clip) == plan.binding["output"]
             and _audio_properties(meta) == plan.binding["audio_properties"],
             "A multicam's timing or output routing changed during the rebuild.")


def _sync_marker(marker, tag):
    # The editor can change a marker without changing its customData.
    return (isinstance(marker, dict) and marker.get("customData") == tag
            and all(marker.get(key) == value for key, value in SYNC_MARKER.items()))


def _check_source(c, part, path, tag):
    meta = c.GetClipProperty()
    _require(_identity(c) == _key(part)
             and meta.get("File Path") == path and meta.get("Start TC") == part["source_start_tc"]
             and _frames(meta, part["fps"]) == part["frames"] and meta.get("Online Status") == "Online"
             and meta.get("Type") == part["kind"] and rate(meta.get("FPS")) == part["fps"]
             and clock(meta.get("Start TC"), meta.get("FPS")) is not None
             and _channels(_mapping(c), meta) == part["channels"] and _clear_bounds(c),
             "A camera source changed during the rebuild.")
    # Check markers last, immediately before AddMarker on the write path.
    markers = c.GetMarkers()
    if tag is None:
        _require(markers == {}, "The source markers changed.")
    else:
        _require(isinstance(markers, dict) and len(markers) == 1
                 and _sync_marker(markers.get(part["marker_frame"]), tag),
                 "A temporary sync marker could not be verified.")


def _source_rows(plan):
    return zip(plan.sources, _inputs(plan.preview["angles"]), plan.binding["paths"])


def _check_sources(plan, tag):
    for clip, part, path in _source_rows(plan):
        _check_source(clip, part, path, tag)


def _check_writable(pm, project, plan):
    _check_context(pm, project, plan)
    _require(project.IsRenderingInProgress() is False, "Rendering must be stopped during a rebuild.")


def _cleanup_markers(clip):
    # A failed read need not leave a temporary sync marker behind. Only
    # retry the read, never the write. An empty dictionary is a valid answer.
    for _ in range(2):
        try:
            markers = clip.GetMarkers()
            if isinstance(markers, dict):
                return markers
        except Exception:
            continue
    raise Refusal("Could not check the remaining sync markers.")


def _cleanup(touched, tag):
    failed = []
    for clip, key, frame in touched:
        try:
            markers = _cleanup_markers(clip)
            tagged = [f for f, m in markers.items() if m.get("customData") == tag]
            _require(_identity(clip) == key, "The source changed before marker cleanup.")
            if tagged:
                # DeleteMarkerByCustomData can select a duplicate. Leave any
                # ambiguous, moved or edited cue for the editor to review.
                if (tagged != [frame] or not _sync_marker(markers[frame], tag)
                        or any(not isinstance(m.get("customData"), str) for m in markers.values())
                        or clip.DeleteMarkerByCustomData(tag) is not True):
                    failed.append({"source_id": key, "frame": frame})
                    continue
            # An AddMarker that lost its tag cannot be undone safely by frame.
            # Never remove anything we do not know is ours.
            remaining = _cleanup_markers(clip)
            if not any(m.get("customData") == tag for m in remaining.values()):
                if frame not in remaining or remaining[frame].get("customData"):
                    continue
        except Exception:
            logger.exception("Could not remove a temporary sync marker")
        failed.append({"source_id": key, "frame": frame})
    return failed


def apply(resolve, pm, project, plan, base):
    """A failed verification must leave both copies available for inspection."""
    preview = plan.preview
    options, error = normalize_options(resolve, {
        "name": preview["copy_name"], "startTimecode": preview["start_tc"], "frameRate": preview["fps"],
        "multicamAudioMode": {"source": "MULTICAM_AUDIO_SOURCE", "silent": "MULTICAM_AUDIO_SOURCE",
                              "reference": "MULTICAM_AUDIO_REFERENCE"}[preview["audio_mode"]],
        "angleSyncMode": "MULTICAM_ANGLE_SYNC_MARKER", "angleNameMode": "MULTICAM_ANGLE_NAME_FILE",
        "detectSameCameraClipsMode": "MULTICAM_DETECT_NONE", "useFullClipExtents": True,
        "createBinForSourceClips": False,
    })
    _require(not error, "The required multicam options are not supported by this Resolve build.")
    # Recovery must never use All Channels, even if a binding aliases a constant.
    _require(options["multicamAudioMode"] not in (3, getattr(resolve, "MULTICAM_AUDIO_ALL", None)),
             "Cannot verify safe multicam audio routing on this build.")
    tag = "multicam-rebuild-" + uuid.uuid4().hex
    touched = []
    result = {"success": False, "status": "incomplete", "name": preview["copy_name"]}
    try:
        _check_context(pm, project, plan)
        _check_sources(plan, None)
        for c, part, path in _source_rows(plan):
            # A previous marker write can give the editor time to relink this source.
            _check_writable(pm, project, plan)
            _check_source(c, part, path, None)
            frame = part["marker_frame"]
            touched.append((c, _key(part), frame))
            _require(c.AddMarker(frame, SYNC_MARKER["color"], SYNC_MARKER["name"], SYNC_MARKER["note"],
                                 SYNC_MARKER["duration"], tag) is True,
                     "Resolve refused a temporary sync marker.")
        mp = project.GetMediaPool()
        existing, parents, clip_bins = _pool(mp)
        _require(not _named(existing, result["name"]) and parents == plan.binding["parents"]
                 and clip_bins == plan.binding["clip_bins"],
                 "The Media Pool changed. Inspect the current clips before trying again.")
        _check_multicam(existing, plan)
        _check_sources(plan, tag)
        _check_writable(pm, project, plan)
        new = mp.CreateMulticamClip(plan.sources, options)
        _require(isinstance(new, (list, tuple)) and len(new) == 1,
                 "Resolve did not return exactly one multicam. Check the destination bin before trying again.")
        result["clip_id"] = _identity(new[0])
    except Refusal as exc:
        result["error"] = str(exc)
    except Exception:
        logger.exception("Unexpected error while rebuilding a multicam")
        result["error"] = "Resolve stopped responding. Inspect the destination bin before retrying."
    finally:
        failed = _cleanup(touched, tag)
    if failed:
        result.setdefault("error", "Check the temporary markers on the listed sources.")
        result.update(marker_cleanup_failed=failed, marker_tag=tag)
    if "error" in result:
        return result
    try:
        _check_context(pm, project, plan)
        fresh = inspect(pm, project, result["clip_id"], base)
        after = fresh.preview
        _check_context(pm, project, plan)
        confirmed, parents, clip_bins = _pool(mp)
        before = plan.binding["clip_bins"]
        expected = {**before, result["clip_id"]: plan.binding["folder"]}
        if result["clip_id"] in before or parents != plan.binding["parents"] or clip_bins != expected:
            return {**result, "error": "The Media Pool changed beyond the expected new copy. "
                    "Check the bin and the returned clip ID before trying again."}
        _require(fresh.binding["output"] == plan.binding["output"]
                 and fresh.binding["audio_properties"] == plan.binding["audio_properties"]
                 and _named(confirmed, result["name"]) == {result["clip_id"]}
                 and fresh.binding["paths"] == plan.binding["paths"],
                 "Could not verify the new clip in the intended folder.")
        _require(after["clip_id"] != preview["clip_id"] and after["name"] == result["name"]
                 and not after["blockers"] and after["start_tc"] == preview["start_tc"]
                 and after["audio_mode"] == preview["audio_mode"] and after["fps"] == preview["fps"]
                 and _layout(after) == _layout(preview)
                 and all(s["status"] == "range_matches" for a in after["angles"] for s in a["segments"] + a["audio"]),
                 "The new multicam's source order, timing or links could not be verified.")
        # Walking every bin and comparing all names can take time. Recheck
        # the current handles after that scan, including the new copy.
        for _, part, path in _source_rows(plan):
            _check_source(confirmed[_key(part)], part, path, None)
        _check_multicam(confirmed, plan)
        _check_multicam(confirmed, fresh)
        _check_context(pm, project, plan)
    except Refusal as exc:
        return {**result, "error": f"A copy was created. {exc} Inspect it before retrying."}
    except Exception:
        # The reply stays path-free. The log says which check refused or what broke.
        logger.exception("Could not verify a rebuilt multicam")
        return {**result, "error": "A copy was created but its layout could not be verified. "
                "Save and inspect it before trying again."}
    return {**result, "status": "rebuilt", "success": True, "layout_verified": True,
            "angles": after["angles"], "fps": after["fps"], "audio_mode": after["audio_mode"],
            "warning": preview["warning"]}
