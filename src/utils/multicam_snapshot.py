"""Find one native multicam's angle tracks in a Resolve project export (#447).

Join by Media Pool DbId -> Sequence/Sm2Sequence DbId -> Sm2TiTrack/Sequence.
Neither the container filename nor the display names establish identity.
This module never follows file paths in the XML or extracts archive entries.
"""
from __future__ import annotations

import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter

from src.utils.input_limits import BoundedZipFile, check_regular_file
from src.utils.output_paths import native_export
from src.utils.multicam_timing import archive_rate, source_frames

_FOLDER = re.compile(r"(?:^|/)MpFolder[^/]*\.xml$")
_CONTAINER = re.compile(r"(?:^|/)SeqContainer(?:\d*\.xml|/[^/]+\.xml)$")
# The two default channel layouts Resolve 21.2.2 exported. The ChannelsBA
# entries point to channel 1 (mono) or 1 and 2 (stereo) of the original.
_AUDIO_HEADER = "000000010000000200000014" + "ChannelsBA".encode("utf-16-be").hex() + "0000000c00"
_AUDIO_TYPE = "00000012" + "AudioType".encode("utf-16-be").hex() + "0000000200"
_LAYOUTS = {
    _AUDIO_HEADER + "0000000c000000020000000100004001" + _AUDIO_TYPE + "00000001": "mono",
    _AUDIO_HEADER + "0000001000000002000000020000400100004002" + _AUDIO_TYPE + "00000000": "stereo",
}


def _elements(node, key):
    containers = node.findall(key)
    if not containers:
        return []
    if len(containers) != 1 or any(e.tag != "Element" or len(e) != 1 for e in containers[0]):
        raise ValueError("Unknown track or item wrapper.")
    return [e[0] for e in containers[0]]


def _xml(archive, name):
    data = archive.read(name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data or b"\0" in data:
        raise ValueError("Unsupported project XML.")
    # Resolve writes names like ListMgt::LmVersion.
    return ET.fromstring(re.sub(rb"(</?\w+)::", rb"\1..", data))


def _segment(item, timeline_fps, *, audio=False):
    if item.tag != ("Sm2TiAudioClip" if audio else "Sm2TiVideoClip"):
        raise ValueError("An angle contains an unsupported item type.")
    for field in ("Start", "Duration", "In", "MediaStartTime", "MediaFilePath",
                  "MediaRef", "MediaFrameRate", "MediaTimemapBA", "MediaTrackIdx", "VirtualAudioTrackBA", "Flags"):
        if len(item.findall(field)) > 1:
            raise ValueError("Ambiguous angle fields.")
    start, duration = int(item.findtext("Start", "")), int(item.findtext("Duration", ""))
    stamp = item.findtext("MediaStartTime")
    media_start = float(stamp) if stamp else None
    if duration <= 0 or (media_start is not None and not math.isfinite(media_start)):
        raise ValueError("Invalid angle timing.")
    if not audio and (item.findtext("MediaTrackIdx") not in (None, "", "0")
                      or item.findtext("Flags") not in (None, "0")):
        raise ValueError("Unverified video stream or flags.")
    rate_blob = item.findtext("MediaFrameRate", "")
    fps = archive_rate(rate_blob)
    segment = {
        "source_id": item.findtext("MediaRef") or None,
        "media_path": item.findtext("MediaFilePath") or None,
        "start": start, "duration": duration, "media_start": media_start,
        "untrimmed": item.findtext("In") in ("", "0"),
        "fps": fps, "drop_frame": rate_blob.endswith("1"),
        "frames": source_frames(item.findtext("MediaTimemapBA", ""), fps, timeline_fps),
    }
    if audio:
        segment.update(media_track=item.findtext("MediaTrackIdx"), flags=item.findtext("Flags"),
                       channel_layout=_LAYOUTS.get(item.findtext("VirtualAudioTrackBA", "").lower()))
    return segment


def _read(archive, clip_id, project_id):
    names = archive.namelist()
    if len(names) != len(set(names)):
        raise ValueError("The export contains duplicate entries.")
    if project_id and _xml(archive, "project.xml").get("DbId") != project_id:
        raise ValueError("The export is from a different project.")
    sequence = None
    owners = Counter()
    for name in names:
        if _FOLDER.search(name):
            for item in _xml(archive, name).iter("Sm2MpMulticamClip"):
                sequences = item.findall("Sequence/Sm2Sequence")
                owners.update(s.get("DbId") for s in sequences)
                if item.get("DbId") == clip_id:
                    if sequence is not None or len(item.findall("Sequence")) != 1 or len(sequences) != 1:
                        raise ValueError("Ambiguous multicam sequence.")
                    sequence = sequences[0]
    sequence_id = sequence.get("DbId") if sequence is not None else None
    if not sequence_id or owners[sequence_id] != 1:
        raise ValueError("Could not identify one multicam sequence. Save the project and try again.")
    if len(sequence.findall("FrameRate")) != 1:
        raise ValueError("Ambiguous multicam clock.")
    frame_rate = sequence.findtext("FrameRate", "")
    timeline_fps = archive_rate(frame_rate)
    angles = []
    for name in names:
        if not _CONTAINER.search(name):
            continue
        container = _xml(archive, name)
        if not any(s.text == sequence_id for s in container.iter("Sequence")):
            continue
        tracks = _elements(container, "VideoTrackVec")
        if angles or not tracks or any(t.tag != "Sm2TiTrack" or len(t.findall("Sequence")) != 1
                                      or t.findtext("Sequence") != sequence_id or t.findtext("Type") != "0"
                                      or t.findtext("Flags") not in (None, "0")
                                      for t in tracks):
            raise ValueError("The multicam track layout is ambiguous.")
        audio = _elements(container, "AudioTrackVec")
        if any(len(t.findall(key)) > 1 for t in tracks + audio for key in ("Sequence", "Type", "Flags", "SubType")):
            raise ValueError("Ambiguous track fields.")
        if audio and (len(audio) != len(tracks) or any(t.tag != "Sm2TiTrack" or t.findtext("Type") != "1"
                                                     or t.findtext("Sequence") != sequence_id for t in audio)):
            raise ValueError("Cannot associate audio tracks with their angles.")
        for index, track in enumerate(tracks, 1):
            segments = [_segment(i, timeline_fps) for i in _elements(track, "Items")]
            sound = []
            if audio:
                lane = audio[index - 1]
                sound = [_segment(i, timeline_fps, audio=True) for i in _elements(lane, "Items")]
                for part in sound:
                    part.update(track_type=lane.findtext("SubType"), track_flags=lane.findtext("Flags"))
            angles.append({"index": index, "name": track.findtext("UserDefinedName") or "",
                           "segments": segments, "audio": sound, "timeline_fps": timeline_fps,
                           "timeline_drop": frame_rate.endswith("1")})
    if not angles:
        raise ValueError("No video angle tracks were found in the project export.")
    return angles


def read_angles(path, clip_id, project_id=None):
    """Internal rows, including private paths for comparison with the live pool."""
    try:
        check_regular_file(path)
        with BoundedZipFile(path) as archive:
            return _read(archive, clip_id, project_id)
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError, RuntimeError,
            ValueError, OverflowError) as exc:
        raise ValueError("Resolve did not export a readable multicam snapshot.") from exc


def snapshot(pm, project, clip_id, base):
    """No SaveProject, user-supplied output location or persistent project copy."""
    project_id = project.GetUniqueId()
    if not project_id or pm.GetCurrentProject().GetUniqueId() != project_id:
        raise ValueError("The active project changed.")
    os.makedirs(base, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mcp_multicam_", dir=base) as folder:
        path = os.path.join(folder, "snapshot.drp")
        exported = native_export(path, lambda staged: pm.ExportProject(project.GetName(), staged, False))
        if not exported or os.path.islink(path):
            raise ValueError("Resolve could not export this project. Save it and try again.")
        angles = read_angles(path, clip_id, project_id)
    if pm.GetCurrentProject().GetUniqueId() != project_id:
        raise ValueError("The active project changed during inspection.")
    return angles
