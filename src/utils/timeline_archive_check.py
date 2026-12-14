"""Does an exported .drt really hold the timeline it was exported from?

Timeline.Export can answer True and leave nothing, an empty file, or a timeline
with clips missing. The archive copy is deleted on the strength of that file, so
the file is opened and its clips are counted against the live timeline first.
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ElementTree
import zipfile
import zlib
from typing import Any, Dict, Optional

from src.utils.input_limits import BoundedZipFile, LimitError

_TRACK_VECTORS = {"video": "VideoTrackVec", "audio": "AudioTrackVec", "subtitle": "SubtitleTrackVec"}
_POOL_FOLDER = re.compile(r"(^|/)MpFolder[^/]*\.xml$")
_SEQUENCE = re.compile(r"(^|/)SeqContainer(\d*\.xml|/[^/]+\.xml)$")
#: Resolve writes element names such as <ListMgt::LmVersion>, which XML does not allow.
_DOUBLE_COLON = re.compile(rb"(</?\w+)::")


def live_item_counts(timeline: Any) -> Optional[Dict[str, int]]:
    """Items per track type on a live timeline, or None when Resolve does not say."""
    counts = {}
    try:
        for kind in _TRACK_VECTORS:
            tracks = timeline.GetTrackCount(kind)
            if tracks is None:
                return None
            counts[kind] = sum(len(timeline.GetItemListInTrack(kind, index) or [])
                               for index in range(1, int(tracks) + 1))
    except Exception:
        return None
    return counts


def _parse(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    return ElementTree.fromstring(_DOUBLE_COLON.sub(rb"\1..", archive.read(name)))


def _timeline_sequence(archive: zipfile.ZipFile, names: list, timeline_name: str) -> Optional[str]:
    """The sequence id of the exported timeline; timelines nested in it are listed too."""
    found = []
    for entry in filter(_POOL_FOLDER.search, names):
        for clip in _parse(archive, entry).iter("Sm2MpTimelineClip"):
            sequence = next(clip.iter("Sm2Sequence"), None)
            if sequence is not None:
                found.append((clip.findtext("Name"), sequence.get("DbId")))
    if len(found) > 1:
        found = [row for row in found if row[0] == timeline_name]
    return found[0][1] if len(found) == 1 else None


def _count_items(archive: zipfile.ZipFile, names: list, sequence: str) -> Dict[str, Dict[str, int]]:
    counts = {kind: {"clips": 0, "transitions": 0} for kind in _TRACK_VECTORS}
    for entry in filter(_SEQUENCE.search, names):
        root = _parse(archive, entry)
        for kind, vector in _TRACK_VECTORS.items():
            for track in root.findall(f"{vector}/Element/Sm2TiTrack"):
                if track.findtext("Sequence") != sequence:
                    continue
                for item in track.findall("Items/Element/*"):
                    counts[kind]["transitions" if item.tag == "Sm2TiTransition" else "clips"] += 1
    return counts


def drt_problem(path: str, timeline_name: str, expected: Optional[Dict[str, int]]) -> Optional[str]:
    """Why the .drt at `path` cannot stand in for the live timeline, or None when it can."""
    try:
        if not os.path.isfile(path) or not os.path.getsize(path):
            return "the exported .drt is missing or empty"
        if expected is None:
            return "Resolve did not say how many clips the archive holds, so the export could not be checked"
        with BoundedZipFile(path) as archive:
            names = archive.namelist()
            if "project.xml" not in names:
                return "the exported file is not a timeline archive"
            sequence = _timeline_sequence(archive, names, timeline_name)
            if sequence is None:
                return "the timeline could not be found in the exported .drt"
            exported = _count_items(archive, names, sequence)
    except (OSError, EOFError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error,
            ElementTree.ParseError, LimitError) as exc:
        return f"the exported .drt could not be read ({type(exc).__name__}: {exc})"
    for kind, live in expected.items():
        clips, transitions = exported[kind]["clips"], exported[kind]["transitions"]
        # A transition is an item of its own in Resolve; accept a build that leaves them out of the list.
        if not clips <= live <= clips + transitions:
            return f"the exported .drt holds {clips} {kind} item(s) and the archive holds {live}"
    return None
