"""One stateful stand-in for DaVinci Resolve, shared by the offline tests.

    resolve = FakeResolve()                                  # "Show" is open, with an empty timeline "Cut"
    item = resolve.timeline.add_item("shot", 86400, 48)      # add_* and lower-case names: set up and inspect
    resolve.answer("Timeline.DeleteClips", False, times=1)   # switches: answer, accept_only, park, without, swap_between
    with mock.patch.object(server, "get_resolve", return_value=resolve): ...
    self.assertEqual(resolve.calls["Timeline.DeleteClips"], 1)

Capitalised names are Resolve's own and behave like its handles: a failure is False or None and does
not raise, an unknown name reads as None (so `hasattr` is always true), `dir()` lists only real
methods, and keyword arguments are refused. A real method that is not modelled looks like one this build
lacks (`resolve.missing` counts such lookups); give it an answer and it exists.

The behaviour follows src/utils/api_truth.py. Calls tied to a page are listed in `page_calls`; only
AddVersion and ApplyGradeFromDRX were measured to need the Color page, so add others there yourself.
Not measured, so build no claim about Resolve on it: the values of the constants; a taken name being
refused for a timeline, a version or a project rename; an append without a timeline answering []; a new
folder not becoming the current one; which timeline is current after the current one was deleted; a
ripple delete moving only the same track.
"""

from __future__ import annotations

import ast
import copy
import os
import threading
from collections import Counter
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from scripts.audit_api_parity import DOCS_PATH, parse_documented_methods

UNTITLED = "Untitled Project"
CLIP_COLORS = ("Orange Apricot Yellow Lime Olive Green Teal Navy Blue Purple Violet Pink Tan Beige Brown "
               "Chocolate").split()
WRITES = ("Add", "Append", "Apply", "Clear", "Copy", "Create", "Delete", "Duplicate", "Grab", "Import",
          "Load", "Move", "Reset", "Set", "Update")
# These render calls move Resolve to the Deliver page, the getter included.
TO_DELIVER = {f"Project.{name}" for name in ("GetCurrentRenderMode", "SetCurrentRenderMode", "AddRenderJob",
                                             "SetCurrentRenderFormatAndCodec", "SetRenderSettings",
                                             "StartRendering")}


@lru_cache(maxsize=1)
def _stub() -> Dict[str, ast.ClassDef]:
    text = (Path(DOCS_PATH).parent / "DaVinciResolveScript.pyi").read_text(encoding="utf-8")
    return {node.name: node for node in ast.parse(text).body if isinstance(node, ast.ClassDef)}


@lru_cache(maxsize=1)
def api_listing() -> Dict[str, Set[str]]:
    """Every documented method by class: the 21.0 scripting README plus the 21.1 typed stub."""
    listing = {name: set(methods) for name, methods in parse_documented_methods(DOCS_PATH).items()}
    for name, node in _stub().items():
        listing.setdefault(name, set()).update(n.name for n in node.body if isinstance(n, ast.FunctionDef))
    return listing


@lru_cache(maxsize=1)
def _constants() -> Dict[str, float]:
    names = [n.target.id for n in _stub()["Resolve"].body if isinstance(n, ast.AnnAssign)]
    return {name: float(value) for value, name in enumerate(names, start=1)}


def _known(key: str) -> str:
    owner, _, method = key.partition(".")
    if method not in api_listing().get(owner, ()):
        raise ValueError(f"{key!r} is not in the Resolve API listing; write it as 'Timeline.DeleteClips'")
    return key


class Handle:
    """A Resolve object. Capitalised names go through the switches, the others are the fake's own state."""

    api = ""

    def __init__(self, resolve: "FakeResolve", name: str = "", uid: Optional[str] = None) -> None:
        self._resolve = resolve
        self.name = name
        self.uid = resolve.new_id(self.api) if uid is None else uid

    def __getattribute__(self, name: str) -> Any:
        if not name[:1].isupper() or name in object.__getattribute__(self, "__dict__"):  # patched by a test
            return object.__getattribute__(self, name)
        return self._resolve.look_up(self, name)

    def __getattr__(self, name: str) -> None:
        if name.startswith("_"):
            raise AttributeError(name)
        return None

    def __dir__(self) -> List[str]:
        resolve = self._resolve
        answered = {key.partition(".")[2] for key in resolve.answers if key.startswith(f"{self.api}.")}
        names = {name for name in dir(type(self)) if name[:1].isupper()} | answered
        return sorted(name for name in names if f"{self.api}.{name}" not in resolve.absent)


class Named(Handle):
    def GetName(self):
        return self.name

    def SetName(self, name):
        self.name = name
        return True

    def GetUniqueId(self):
        return self.uid


class Marked(Named):
    """Markers, clip colour and in/out marks, as pool clips, timelines and timeline items have them."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.markers: Dict[int, Dict[str, Any]] = {}

    def _drop_markers(self, wanted) -> bool:
        gone = [frame for frame, marker in self.markers.items() if wanted(frame, marker)]
        for frame in gone:
            del self.markers[frame]
        return bool(gone)

    def AddMarker(self, frame, color, name, note, duration, custom_data=""):
        if frame in self.markers:
            return False
        self.markers[frame] = {"color": color, "duration": duration, "note": note, "name": name,
                               "customData": custom_data or ""}
        return True

    def GetMarkers(self):
        return copy.deepcopy(self.markers)

    def DeleteMarkerAtFrame(self, frame):
        return self._drop_markers(lambda at, _: at == frame)

    def DeleteMarkersByColor(self, color):
        return self._drop_markers(lambda _, marker: color in ("All", marker["color"]))

    def GetMarkerByCustomData(self, custom_data):
        return next((dict(m) for m in self.markers.values() if m["customData"] == custom_data), {})

    def DeleteMarkerByCustomData(self, custom_data):
        first = next((at for at, m in self.markers.items() if m["customData"] == custom_data), None)
        return self._drop_markers(lambda at, _: at == first)

    def GetMarkerCustomData(self, frame):
        return self.markers.get(frame, {}).get("customData", "")

    def UpdateMarkerCustomData(self, frame, custom_data):
        if frame not in self.markers:
            return False
        self.markers[frame]["customData"] = custom_data
        return True


class Ranged(Marked):
    """In/out marks: kept exactly as given. Marks a user sets count from the timeline start."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.marks: Dict[str, Dict[str, int]] = {}

    def GetMarkInOut(self):
        return copy.deepcopy(self.marks)

    def SetMarkInOut(self, mark_in, mark_out, kind="all"):
        for name in ("video", "audio") if kind == "all" else (kind,):
            self.marks[name] = {"in": mark_in, "out": mark_out}
        return True

    def ClearMarkInOut(self, kind="all"):
        for name in ("video", "audio") if kind == "all" else (kind,):
            self.marks.pop(name, None)
        return True


class FakeClip(Ranged):
    api = "MediaPoolItem"

    def __init__(self, resolve, name, uid=None, *, path="", frames=100, audio=False, timeline=None):
        super().__init__(resolve, name, uid)
        self.frames, self.audio, self.timeline, self.color = frames, audio, timeline, ""
        self.metadata: Dict[str, str] = {}
        self.properties = {"File Path": path, "File Name": os.path.basename(path), "Frames": str(frames),
                           "Type": "Timeline" if timeline else "Video + Audio" if audio else "Video"}

    def GetClipProperty(self, key=""):
        return self.properties.get(key, "") if key else {"Clip Name": self.name, **self.properties}

    def SetClipProperty(self, key, value):
        self.properties[key] = value
        return True

    def GetMetadata(self, key=""):
        return self.metadata.get(key, "") if key else dict(self.metadata)

    def SetMetadata(self, key, value=None):
        self.metadata.update(key if isinstance(key, dict) else {key: value})
        return True

    def GetClipColor(self):
        return self.color

    def SetClipColor(self, color):
        if color not in CLIP_COLORS:
            return False
        self.color = color
        return True

    def ClearClipColor(self):
        self.color = ""
        return True


class FakeFolder(Handle):
    api = "Folder"

    def __init__(self, resolve, name, uid=None):
        super().__init__(resolve, name, uid)
        self.clips: List[FakeClip] = []
        self.folders: List[FakeFolder] = []

    def add_clip(self, name, path=None, *, uid=None, frames=100, audio=False) -> FakeClip:
        path = os.path.join("media", name) if path is None else path
        self.clips.append(FakeClip(self._resolve, name, uid, path=path, frames=frames, audio=audio))
        return self.clips[-1]

    def add_folder(self, name, uid=None) -> "FakeFolder":
        self.folders.append(FakeFolder(self._resolve, name, uid))
        return self.folders[-1]

    def walk(self):
        yield self
        for folder in self.folders:
            yield from folder.walk()

    def GetName(self):  # and no SetName: Resolve cannot rename a media pool folder
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return list(self.folders)


class FakePool(Handle):
    api = "MediaPool"

    def __init__(self, resolve, project):
        super().__init__(resolve)
        self.project = project
        self.root = self.current = FakeFolder(resolve, "Master")

    def _take_out(self, clips) -> List[FakeClip]:
        taken = []
        for folder in self.root.walk():
            taken += [clip for clip in folder.clips if clip in clips]
            folder.clips = [clip for clip in folder.clips if clip not in clips]
        return taken

    def GetUniqueId(self):
        return self.uid

    def GetRootFolder(self):
        return self.root

    def GetCurrentFolder(self):
        return self.current

    def SetCurrentFolder(self, folder):
        if folder not in list(self.root.walk()):
            return False
        self.current = folder
        return True

    def AddSubFolder(self, folder, name):
        return folder.add_folder(name)

    def DeleteFolders(self, folders):
        found = [f for f in self.root.walk() if f in folders and f is not self.root]
        for parent in list(self.root.walk()):
            parent.folders = [f for f in parent.folders if f not in found]
        if self.current not in list(self.root.walk()):
            self.current = self.root
        return bool(found)

    def ImportMedia(self, paths):
        return [self.current.add_clip(os.path.basename(path), path) for path in paths if os.path.exists(path)]

    def DeleteClips(self, clips):
        return bool(self._take_out(clips))

    def MoveClips(self, clips, folder):
        moved = self._take_out(clips)
        folder.clips += moved
        return bool(moved)

    def CreateEmptyTimeline(self, name):
        if any(timeline.name == name for timeline in self.project.timelines):
            return None
        return self.project.add_timeline(name, current=True)

    def CreateTimelineFromClips(self, name, *clips):
        rows = _clip_rows(clips)
        if not rows or any(row["mediaPoolItem"] not in self.current.clips for row in rows):
            return None
        timeline = self.CreateEmptyTimeline(name)
        if timeline:
            for row in rows:
                timeline.place({**row, "trackIndex": 1})
        return timeline

    def AppendToTimeline(self, *clips):
        timeline = self.project.current
        return [item for row in _clip_rows(clips) for item in timeline.place(row)] if timeline else []

    def DeleteTimelines(self, timelines):
        project = self.project
        found = [timeline for timeline in project.timelines if timeline in timelines]
        project.timelines = [timeline for timeline in project.timelines if timeline not in found]
        self._take_out([timeline.clip for timeline in found])
        if project.current in found:
            project.current = project.timelines[0] if project.timelines else None
        return bool(found)


def _clip_rows(clips) -> List[Dict[str, Any]]:
    clips = clips[0] if len(clips) == 1 and isinstance(clips[0], (list, tuple)) else clips
    return [clip if isinstance(clip, dict) else {"mediaPoolItem": clip} for clip in clips]


class FakeGraph(Handle):
    """A view of its owner's nodes, so an old handle follows the item's current version."""

    api = "Graph"

    def __init__(self, resolve, owner):
        super().__init__(resolve)
        self.owner = owner

    def _node(self, index) -> Optional[Dict[str, Any]]:
        nodes = self.owner.nodes
        return nodes[index - 1] if 1 <= index <= len(nodes) else None

    def GetNumNodes(self):
        return len(self.owner.nodes)

    def GetNodeLabel(self, index):
        return (self._node(index) or {}).get("label", "")

    def GetToolsInNode(self, index):
        return list((self._node(index) or {}).get("tools", ())) or None

    def GetLUT(self, index):
        return (self._node(index) or {}).get("lut", "")

    def SetLUT(self, index, path):
        if self._node(index) is None or path not in self._resolve.luts:
            return False
        self._node(index)["lut"] = path
        return True

    def SetNodeEnabled(self, index, enabled):
        if self._node(index) is None:
            return False
        self._node(index)["enabled"] = bool(enabled)
        return True

    def ApplyGradeFromDRX(self, path, mode):
        """The grade is one node whose only tool is named after the file, so grades can be told apart."""
        if not os.path.isfile(path):
            return False
        self.owner.nodes[:] = [_new_node(Path(path).stem)]
        return True

    def ResetAllGrades(self):
        self.owner.nodes[:] = [_new_node()]
        return True


def _new_node(*tools) -> Dict[str, Any]:
    return {"label": "", "lut": "", "tools": list(tools), "enabled": True, "cdl": None}


class FakeItem(Marked):
    api = "TimelineItem"

    def __init__(self, resolve, name, start, duration, *, uid=None, clip=None, left=0):
        super().__init__(resolve, name, uid)
        self.start, self.duration, self.clip, self.left = start, duration, clip, left
        self.color, self.enabled = "", True
        self.linked: List[FakeItem] = []
        self.timeline: Optional[FakeTimeline] = None
        self.properties = {"Pan": 0.0, "Tilt": 0.0, "ZoomX": 1.0, "ZoomY": 1.0, "Opacity": 100.0}
        self.version = "Version 1"
        self.versions = {self.version: [_new_node()]}

    @property
    def end(self) -> int:
        return self.start + self.duration

    @property
    def nodes(self) -> List[Dict[str, Any]]:
        return self.versions[self.version]

    def GetStart(self, subframe=False):
        return self.start

    def GetEnd(self, subframe=False):
        return self.end

    def GetDuration(self, subframe=False):
        return self.duration

    def GetLeftOffset(self, subframe=False):
        return self.left

    def GetRightOffset(self, subframe=False):
        return self.clip.frames - self.left - self.duration if self.clip else 0

    def GetSourceStartFrame(self):
        return self.left

    def GetMediaPoolItem(self):
        return self.clip

    def GetLinkedItems(self):
        return list(self.linked)

    def GetTakesCount(self):  # Resolve answers 0 for an item without takes, picture or sound
        return 0

    def GetFusionCompCount(self):
        return 0

    def GetTrackTypeAndIndex(self):
        return next(([kind, index] for kind, index, track in self.timeline.each_track() if self in track.items), None)

    def GetProperty(self, key=None):
        if self.clip is None:  # generators, titles, transitions and subtitles
            return None
        return dict(self.properties) if key is None else self.properties.get(key)

    def SetProperty(self, key, value):
        if key not in self.properties:
            return False
        self.properties[key] = value
        return True

    def GetClipEnabled(self):
        return self.enabled

    def SetClipEnabled(self, enabled):
        self.enabled = bool(enabled)
        return True

    def GetClipColor(self):
        return self.color

    def SetClipColor(self, color):
        if color not in CLIP_COLORS:
            return False
        if self.clip is not None:  # on a generator or title it says True and keeps nothing
            self.color = color
        return True

    def ClearClipColor(self):
        self.color = ""
        return True

    def GetNodeGraph(self, layer=1):
        return FakeGraph(self._resolve, self)

    def GetCurrentVersion(self):
        return {"versionName": self.version, "versionType": 0}

    def GetVersionNameList(self, kind):
        return list(self.versions) if kind == 0 else []

    def AddVersion(self, name, kind):
        """The new version copies the grade and becomes the current one."""
        if kind != 0 or name in self.versions:
            return False
        self.versions[name] = copy.deepcopy(self.nodes)
        self.version = name
        return True

    def LoadVersionByName(self, name, kind):
        if kind != 0 or name not in self.versions:
            return False
        self.version = name
        return True

    def DeleteVersionByName(self, name, kind):
        if kind != 0 or name not in self.versions or name == self.version:
            return False
        del self.versions[name]
        return True

    def SetCDL(self, cdl):
        index = int(cdl.get("NodeIndex", 0))
        if not 1 <= index <= len(self.nodes):
            return False
        self.nodes[index - 1]["cdl"] = dict(cdl)
        return True

    def CopyGrades(self, targets):
        for target in targets:
            target.nodes[:] = copy.deepcopy(self.nodes)
        return bool(targets)


class FakeTimeline(Ranged):
    api = "Timeline"

    def __init__(self, resolve, name, uid=None, *, project, start=86400, fps=24):
        super().__init__(resolve, name, uid)
        self.project, self.start = project, start
        self.playhead = start
        self.settings = {"timelineFrameRate": str(fps), "timelineResolutionWidth": "1920",
                         "timelineResolutionHeight": "1080"}
        self.tracks: Dict[str, List[SimpleNamespace]] = {"video": [], "audio": [], "subtitle": []}
        self.nodes: List[Dict[str, Any]] = []
        self.add_track("video")
        self.add_track("audio")
        self.clip = FakeClip(resolve, name, timeline=self)

    def add_track(self, kind) -> None:
        tracks = self.tracks[kind]
        tracks.append(SimpleNamespace(name=f"{kind.title()} {len(tracks) + 1}", items=[], enabled=True, locked=False))

    def add_item(self, name, start, duration, *, kind="video", track=1, uid=None, clip=None, left=0) -> FakeItem:
        """Put an item on a track. `start` is absolute, like GetStart: the timeline begins at 86400."""
        while len(self.tracks[kind]) < track:
            self.add_track(kind)
        item = FakeItem(self._resolve, name, start, duration, uid=uid, clip=clip, left=left)
        item.timeline = self
        items = self.tracks[kind][track - 1].items
        items.append(item)
        items.sort(key=lambda each: each.start)
        return item

    def each_track(self):
        for kind, tracks in self.tracks.items():
            for index, track in enumerate(tracks, start=1):
                yield kind, index, track

    def place(self, row) -> List[FakeItem]:
        """What AppendToTimeline does with one row: endFrame is exclusive, recordFrame absolute. A record
        range that is taken places nothing and still answers with an item, one without an id.
        Start and end are source frames: a clip with its own "FPS" fills a rounded-down count of these."""
        clip, index = row["mediaPoolItem"], int(row.get("trackIndex", 1))
        left = int(row.get("startFrame", 0))
        duration = int(row.get("endFrame", clip.frames)) - left
        if clip.properties.get("FPS"):
            duration = int(duration * self._rate / Fraction(str(clip.properties["FPS"])))
        kinds = {1: ["video"], 2: ["audio"]}.get(row.get("mediaType"), ["video", "audio"] if clip.audio else ["video"])
        placed = []
        for kind in kinds:
            track = self._track(kind, index)
            if track is None:
                continue
            start = int(row.get("recordFrame", max([self.start, *(item.end for item in track.items)])))
            if any(item.start < start + duration and start < item.end for item in track.items):
                placed.append(FakeItem(self._resolve, clip.name, start, duration, uid="", clip=clip, left=left))
            else:
                placed.append(self.add_item(clip.name, start, duration, kind=kind, track=index, clip=clip, left=left))
        for item in placed:
            item.linked = [other for other in placed if other is not item]
        return placed

    def _track(self, kind, index) -> Any:
        tracks = self.tracks.get(kind, [])
        return tracks[index - 1] if 1 <= index <= len(tracks) else None

    def _set_track(self, kind, index, field, value) -> bool:
        track = self._track(kind, index)
        if track is None:
            return False
        setattr(track, field, value)
        return True

    @property
    def _rate(self) -> Fraction:
        return Fraction(str(self.settings["timelineFrameRate"]).removesuffix(" DF"))

    @property
    def fps(self) -> int:
        return round(self._rate)

    @property
    def _dropped(self) -> int:
        """Labels skipped a minute: only a rate set as "29.97 DF" or "59.94 DF" skips any."""
        return self.fps // 15 if str(self.settings["timelineFrameRate"]).endswith(" DF") else 0

    def _timecode(self, frame) -> str:
        drop, separator = self._dropped, ":"
        if drop:
            separator = ";"
            short, full = self.fps * 60 - drop, self.fps * 60
            tens, rest = divmod(frame, full + 9 * short)
            frame += drop * (9 * tens + (1 + (rest - full) // short if rest >= full else 0))
        seconds, frames = divmod(frame, self.fps)
        return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}{separator}{frames:02d}"

    def GetStartFrame(self):
        return self.start

    def GetEndFrame(self):
        return max([self.start, *(item.end for _, _, track in self.each_track() for item in track.items)])

    def GetStartTimecode(self):
        return self._timecode(self.start)

    def GetCurrentTimecode(self):
        return self._timecode(self.playhead)

    def SetCurrentTimecode(self, timecode):
        try:
            hours, minutes, seconds, frames = (int(part) for part in timecode.replace(";", ":").split(":"))
        except ValueError:
            return False
        minutes += hours * 60
        self.playhead = (minutes * 60 + seconds) * self.fps + frames - self._dropped * (minutes - minutes // 10)
        return True

    def GetCurrentVideoItem(self):
        return next((item for track in reversed(self.tracks["video"]) for item in track.items
                     if item.start <= self.playhead < item.end), None)

    def GetSetting(self, key=""):
        return self.settings.get(key) if key else dict(self.settings)

    def SetSetting(self, key, value):
        self.settings[key] = value
        return True

    def GetMediaPoolItem(self):
        return self.clip

    def GetNodeGraph(self):
        return FakeGraph(self._resolve, self)

    def GetTrackCount(self, kind):
        return len(self.tracks.get(kind, []))

    def AddTrack(self, kind, sub_type=None):
        if kind not in self.tracks:
            return False
        self.add_track(kind)
        return True

    def DeleteTrack(self, kind, index):
        if self._track(kind, index) is None:
            return False
        del self.tracks[kind][index - 1]
        return True

    def GetTrackName(self, kind, index):
        return getattr(self._track(kind, index), "name", None)

    def SetTrackName(self, kind, index, name):
        return self._set_track(kind, index, "name", name)

    def GetIsTrackEnabled(self, kind, index):
        return getattr(self._track(kind, index), "enabled", False)

    def SetTrackEnable(self, kind, index, enabled):
        return self._set_track(kind, index, "enabled", bool(enabled))

    def GetIsTrackLocked(self, kind, index):
        return getattr(self._track(kind, index), "locked", False)

    def SetTrackLock(self, kind, index, locked):
        return self._set_track(kind, index, "locked", bool(locked))

    def GetItemListInTrack(self, kind, index):
        return list(getattr(self._track(kind, index), "items", []))

    def DeleteClips(self, items, ripple=False):
        """Deletes exactly the items passed: linked audio stays."""
        tracks = [track for _, _, track in self.each_track() if any(item in items for item in track.items)]
        if not tracks or any(track.locked for track in tracks):
            return False
        for track in tracks:
            gone = [item for item in track.items if item in items]
            track.items = [item for item in track.items if item not in items]
            for item in track.items if ripple else ():
                item.start -= sum(other.duration for other in gone if other.start < item.start)
        return True

    def SetClipsLinked(self, items, linked):
        """Links the items to one another, or unlinks them, as Resolve's Link Clips does."""
        items = list(items or [])
        if not items or any(self not in (item.timeline,) for item in items if hasattr(item, "timeline")):
            return False
        for item in items:
            item.linked = [other for other in items if other is not item] if linked else []
        return True

    def DuplicateTimeline(self, name):
        """The copy becomes the current timeline."""
        if any(timeline.name == name for timeline in self.project.timelines):
            return None
        twin = self.project.add_timeline(name, start=self.start, current=True)
        twin.settings, twin.markers, twin.marks, twin.nodes = copy.deepcopy(
            (self.settings, self.markers, self.marks, self.nodes))
        copies: Dict[FakeItem, FakeItem] = {}
        for kind, tracks in self.tracks.items():
            twin.tracks[kind] = []
            for track in tracks:
                twin.tracks[kind].append(SimpleNamespace(**{**vars(track), "items": []}))
                for item in track.items:
                    new = copies[item] = copy.copy(item)
                    new.uid, new.timeline = self._resolve.new_id(item.api), twin
                    new.markers, new.versions, new.properties = copy.deepcopy(
                        (item.markers, item.versions, item.properties))
                    twin.tracks[kind][-1].items.append(new)
        for item, new in copies.items():
            new.linked = [copies[other] for other in item.linked if other in copies]
        return twin

    def GrabStill(self):
        still = FakeStill(self._resolve)
        self.project.gallery.current.stills.append(still)
        return still

    def Export(self, path, kind, subtype=None):
        if not isinstance(kind, float) or kind not in _constants().values():
            return False
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"fake export of {self.name}\n")
        return True


class FakeStill(Handle):
    api = "GalleryStill"


class FakeAlbum(Handle):
    api = "GalleryStillAlbum"

    def __init__(self, resolve, name):
        super().__init__(resolve, name)
        self.stills: List[FakeStill] = []

    def GetStills(self):
        return list(self.stills)

    def GetLabel(self, still):
        return still.name if still in self.stills else ""

    def SetLabel(self, still, label):
        if still not in self.stills:
            return False
        still.name = label
        return True

    def DeleteStills(self, stills):
        before = len(self.stills)
        self.stills = [still for still in self.stills if still not in stills]
        return len(self.stills) < before

    def ExportStills(self, stills, folder, prefix, kind):
        return False  # needs the Gallery panel on screen, which no script can see or open


class FakeGallery(Handle):
    api = "Gallery"

    def __init__(self, resolve):
        super().__init__(resolve)
        self.albums = [FakeAlbum(resolve, "Stills 1")]
        self.current = self.albums[0]

    def GetGalleryStillAlbums(self):
        return list(self.albums)

    def GetCurrentStillAlbum(self):
        return self.current

    def SetCurrentStillAlbum(self, album):
        if album not in self.albums:
            return False
        self.current = album
        return True

    def CreateGalleryStillAlbum(self):
        self.albums.append(FakeAlbum(self._resolve, f"Stills {len(self.albums) + 1}"))
        return self.albums[-1]

    def GetAlbumName(self, album):
        return album.name

    def SetAlbumName(self, album, name):
        album.name = name
        return True


class FakeProject(Named):
    api = "Project"

    def __init__(self, resolve, name, uid=None, *, saved=True):
        super().__init__(resolve, name, uid)
        self.saved, self.dirty = saved, False
        self.pool = FakePool(resolve, self)
        self.gallery = FakeGallery(resolve)
        self.timelines: List[FakeTimeline] = []
        self.current: Optional[FakeTimeline] = None
        self.settings = {"timelineFrameRate": "24"}
        self.jobs: List[Dict[str, Any]] = []
        self.job_status: Dict[str, Dict[str, Any]] = {}
        self.rendering = False
        self.render_settings: Dict[str, Any] = {}
        self.render_format = {"format": "mp4", "codec": "H264"}
        self.render_mode = 1

    @property
    def root(self) -> FakeFolder:
        return self.pool.root

    def add_timeline(self, name, *, uid=None, start=86400, fps=24, current=False) -> FakeTimeline:
        timeline = FakeTimeline(self._resolve, name, uid, project=self, start=start, fps=fps)
        self.timelines.append(timeline)
        self.pool.current.clips.append(timeline.clip)
        if current or self.current is None:
            self.current = timeline
        return timeline

    def finish_render(self) -> None:
        """Let the running jobs complete. Nothing is written to disk."""
        self.rendering = False
        for status in self.job_status.values():
            if status["JobStatus"] == "Rendering":
                status.update(JobStatus="Complete", CompletionPercentage=100)

    def SetName(self, name):
        projects = self._resolve.manager.projects
        if name in projects or self.name == UNTITLED:
            return False
        projects[name] = projects.pop(self.name)
        self.name = name
        return True

    def GetMediaPool(self):
        return self.pool

    def GetGallery(self):
        return self.gallery

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1] if 1 <= index <= len(self.timelines) else None

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, timeline):
        if timeline not in self.timelines:
            return False
        self.current = timeline
        return True

    def GetSetting(self, key=""):
        return self.settings.get(key) if key else dict(self.settings)

    def SetSetting(self, key, value):
        if key == "timelinePlaybackFrameRate":
            return False
        self.settings[key] = value
        return True

    def GetRenderFormats(self):
        return {"MP4": "mp4", "QuickTime": "mov", "Wave": "wav"}

    def GetRenderCodecs(self, name):
        return {"mp4": {"H.264": "H264"}, "mov": {"Apple ProRes 422 HQ": "ProRes422HQ"}}.get(name, {})

    def GetCurrentRenderFormatAndCodec(self):
        return dict(self.render_format)

    def SetCurrentRenderFormatAndCodec(self, name, codec):
        if codec not in FakeProject.GetRenderCodecs(self, name).values():
            return False
        self.render_format = {"format": name, "codec": codec}
        return True

    def GetCurrentRenderMode(self):
        return self.render_mode

    def SetCurrentRenderMode(self, mode):
        self.render_mode = mode
        return True

    def SetRenderSettings(self, settings):
        """Adds to what was set before. An empty name or folder rejects the lot; marks are absolute
        frames, and one before the timeline start is moved to the start."""
        if any(key in settings and not settings[key] for key in ("CustomName", "TargetDir")):
            return False
        start = self.current.start if self.current else 0
        self.render_settings.update(settings)
        self.render_settings.update({key: max(start, settings[key]) for key in ("MarkIn", "MarkOut") if key in settings})
        return True

    def AddRenderJob(self):
        chosen, timeline = self.render_settings, self.current
        if not chosen.get("TargetDir") or timeline is None:
            return ""
        job = self._resolve.new_id("RenderJob")
        self.jobs.append({
            "JobId": job, "RenderJobName": f"Job {len(self.jobs) + 1}", "TimelineName": timeline.name,
            "TargetDir": chosen["TargetDir"],
            "OutputFilename": f"{chosen.get('CustomName', timeline.name)}.{self.render_format['format']}",
            "MarkIn": chosen.get("MarkIn", timeline.start),
            "MarkOut": chosen.get("MarkOut", FakeTimeline.GetEndFrame(timeline) - 1),
            "RenderMode": "Single clip" if self.render_mode == 1 else "Individual clips",
            "VideoFormat": self.render_format["format"], "VideoCodec": self.render_format["codec"]})
        self.job_status[job] = {"JobStatus": "Ready", "CompletionPercentage": 0}
        return job

    def GetRenderJobList(self):
        return copy.deepcopy(self.jobs)

    def GetRenderJobStatus(self, job):
        return dict(self.job_status.get(job, {}))

    def DeleteRenderJob(self, job):
        self.jobs = [each for each in self.jobs if each["JobId"] != job]
        return self.job_status.pop(job, None) is not None

    def DeleteAllRenderJobs(self):
        self.jobs, self.job_status = [], {}
        return True

    def StartRendering(self, *jobs):
        """Takes (id, id, ...), ([id, ...], interactive) or nothing for every job."""
        chosen = jobs[0] if jobs and isinstance(jobs[0], (list, tuple)) else [j for j in jobs if isinstance(j, str)]
        chosen = list(chosen) or list(self.job_status)
        if not chosen or any(job not in self.job_status for job in chosen) or self._resolve.render_wedged:
            return False
        self.rendering = True
        for job in chosen:
            self.job_status[job].update(JobStatus="Rendering", CompletionPercentage=0)
        return True

    def StopRendering(self):
        self.rendering = False
        for status in self.job_status.values():
            if status["JobStatus"] == "Rendering":
                status["JobStatus"] = "Cancelled"

    def IsRenderingInProgress(self):
        return self.rendering or self._resolve.render_wedged


class FakeManager(Handle):
    api = "ProjectManager"

    def __init__(self, resolve):
        super().__init__(resolve)
        self.projects: Dict[str, FakeProject] = {}
        self.open: Optional[FakeProject] = None
        self.database = {"DbType": "Disk", "DbName": "Local Database"}

    def leave(self) -> None:
        """Drop the open project. Work it did not save is lost, and a running render wedges Resolve."""
        project = self.open
        if project is None:
            return
        self._resolve.render_wedged = self._resolve.render_wedged or project.rendering
        if project.dirty or not (project.saved or project.name == UNTITLED):
            self._resolve.lost.append(project.name)
        if not project.saved:
            self.projects.pop(project.name, None)
        project.dirty, self.open = False, None

    def _show(self, project) -> FakeProject:
        if project is not self.open:
            self.leave()
            self.open = project
        return project

    def GetCurrentProject(self):
        return self.open

    def GetProjectListInCurrentFolder(self):
        return [name for name, project in self.projects.items() if project.saved]

    def GetCurrentDatabase(self):
        return dict(self.database)

    def LoadProject(self, name):
        return self._show(self.projects[name]) if name in self.projects else None

    def CreateProject(self, name, media_location=None):
        if name in self.projects:
            return None
        self.leave()
        self.projects[name] = self.open = FakeProject(self._resolve, name, saved=False)
        return self.open

    def SaveProject(self):
        if self.open is None or self.open.name == UNTITLED:
            return False
        self.open.saved, self.open.dirty = True, False
        return True

    def CloseProject(self, project):
        if project is None or project is not self.open:
            return False
        self.leave()
        self.open = FakeProject(self._resolve, UNTITLED, saved=False)
        return True

    def DeleteProject(self, name):
        if name not in self.projects or self.projects[name] is self.open:
            return False
        del self.projects[name]
        return True


class Parked:
    """One named call that does not come back until `release()`, or the end of the `with` block."""

    def __init__(self) -> None:
        self.called, self.released = threading.Event(), threading.Event()

    def wait_until_called(self, limit: float = 60.0) -> None:
        if not self.called.wait(limit):
            raise AssertionError("the parked call was never made")

    def release(self) -> None:
        self.released.set()

    def __enter__(self) -> "Parked":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class FakeResolve(Handle):
    api = "Resolve"

    def __init__(self, project: str = "Show", timeline: Optional[str] = "Cut", *, page: str = "edit",
                 version: str = "19.1.3.7") -> None:
        self._resolve = self
        self._lock = threading.Lock()
        self._ids: Counter = Counter()
        self._parked: Dict[str, Parked] = {}
        self._swaps: List[SimpleNamespace] = []
        self._fetched: Set[str] = set()
        self.calls: Counter = Counter()                  # "Timeline.GetName" -> how often
        self.log: List[Tuple[str, tuple]] = []           # the same calls in order, with their arguments
        self.missing: Counter = Counter()                # names looked up that this build does not have
        self.answers: Dict[str, List[SimpleNamespace]] = {}
        self.absent: Set[str] = set()
        self.page_calls = {"TimelineItem.AddVersion": "color", "Graph.ApplyGradeFromDRX": "color",
                           "Timeline.DeleteClips": "edit"}  # answer False on any other page
        self.luts: Set[str] = set()                      # what SetLUT can find
        self.lost: List[str] = []                        # projects left with unsaved work
        self.render_wedged = False
        self.page, self.version = page, version
        super().__init__(self)
        self.manager = FakeManager(self)
        self.manager.open = self.add_project(project)
        if timeline:
            self.project.add_timeline(timeline)

    # --- set up and inspect -------------------------------------------------

    @property
    def project(self) -> FakeProject:
        return self.manager.open

    @property
    def timeline(self) -> Optional[FakeTimeline]:
        return self.project.current

    def add_project(self, name, uid=None) -> FakeProject:
        self.manager.projects[name] = FakeProject(self, name, uid)
        return self.manager.projects[name]

    def new_id(self, kind: str) -> str:
        self._ids[kind] += 1
        return f"{kind}-{self._ids[kind]}"

    # --- switches: every `key` is "Class.Method" ----------------------------

    def answer(self, key, value, *, times: Optional[int] = None, on: Optional[Handle] = None) -> None:
        """Answer `value` and do nothing (raise it if it is an exception), for the next `times` calls or for
        good, on every handle or only `on`. Answers limited by `times` are used up in order."""
        rules = [rule for rule in self.answers.get(_known(key), []) if rule.left is not None or rule.on is not on]
        self.answers[key] = [*rules, SimpleNamespace(value=value, left=times, on=on)]

    def accept_only(self, key, *, times: Optional[int] = None, on: Optional[Handle] = None) -> None:
        """Say True and change nothing."""
        self.answer(key, True, times=times, on=on)

    def normal(self, key) -> None:
        """Take back every answer planned for this call."""
        self.answers.pop(_known(key), None)

    def without(self, key) -> None:
        """This build does not have the method."""
        self.absent.add(_known(key))

    def park(self, key) -> Parked:
        """Hold every call of this name from now on until released. Make the call from a daemon thread."""
        self._parked[_known(key)] = Parked()
        return self._parked[key]

    def swap_between(self, first, second, *, project: Optional[FakeProject] = None,
                     timeline: Optional[FakeTimeline] = None) -> None:
        """Once `first` was called, open `project` or `timeline` just before the next call of `second`, as
        another user of the same Resolve would. Happens once; the two names may be the same."""
        self._swaps.append(SimpleNamespace(first=_known(first), second=_known(second), armed=False,
                                           project=project, timeline=timeline))

    # --- how a call is answered ---------------------------------------------

    def look_up(self, owner: Handle, name: str) -> Any:
        key = f"{owner.api}.{name}"
        method = getattr(type(owner), name, None)
        if key not in self.absent and (method is not None or key in self.answers):
            return lambda *args: self._call(key, owner, method, args)
        if owner is self and name in _constants():
            return self._constant(name)
        self.missing[key] += 1
        return None

    def _constant(self, name: str) -> Optional[float]:
        """Constants appear late: some with the first media pool, some with the first timeline."""
        if name.startswith(("CLOUD_", "KEYFRAME_MODE_")):
            ready = True
        elif name.startswith("AUDIO_SYNC_"):
            ready = "MediaPool" in self._fetched
        elif name.startswith(("SUBTITLE_", "AUTO_CAPTION_", "EXPORT_")):
            ready = "Timeline" in self._fetched
        else:
            ready = bool(self._fetched)
        return _constants()[name] if ready else None

    def _call(self, key: str, owner: Handle, method, args: tuple) -> Any:
        with self._lock:
            self.calls[key] += 1
            self.log.append((key, args))
            self._swap(key)
            parked = self._parked.get(key)
        if parked is not None:
            parked.called.set()
            parked.released.wait()
        with self._lock:
            rule = self._planned(key, owner)
        if rule is not None:
            if isinstance(rule.value, BaseException):
                raise rule.value
            return rule.value
        if method is None:
            return None  # the planned answers ran out
        if key in TO_DELIVER:
            self.page = "deliver"
        if self.page_calls.get(key, self.page) != self.page:
            return False
        result = method(owner, *args)
        if isinstance(result, (FakePool, FakeTimeline)):
            self._fetched.add(result.api)
        if result and key.partition(".")[2].startswith(WRITES) and owner not in (self, self.manager) and self.project:
            self.project.dirty = True
        return result

    def _swap(self, key: str) -> None:
        for swap in list(self._swaps):
            if swap.armed and key == swap.second:
                self._swaps.remove(swap)
                if swap.project is not None:
                    self.manager.open = swap.project
                if swap.timeline is not None:
                    swap.timeline.project.current = swap.timeline
            elif key == swap.first:
                swap.armed = True

    def _planned(self, key: str, owner: Handle) -> Optional[SimpleNamespace]:
        for rule in self.answers.get(key, []):
            if rule.on in (None, owner) and rule.left != 0:
                if rule.left is not None:
                    rule.left -= 1
                return rule
        return None

    # --- Resolve's own methods ----------------------------------------------

    def GetProjectManager(self):
        return self.manager

    def GetVersion(self):
        return [*(int(part) for part in self.version.split(".")), ""]

    def GetVersionString(self):
        return self.version

    def GetProductName(self):
        return "DaVinci Resolve Studio"

    def GetCurrentPage(self):
        return self.page

    def OpenPage(self, page):
        if page not in ("media", "cut", "edit", "fusion", "color", "fairlight", "deliver"):
            return False
        self.page = page
        return True

    def Quit(self):
        if self.render_wedged or (self.project and self.project.rendering):
            return False
        self.manager.leave()
        return True


def handle_classes() -> List[type]:
    """Every fake class that stands for a Resolve class."""
    found, queue = [], [Handle]
    while queue:
        cls = queue.pop()
        queue += cls.__subclasses__()
        found += [cls] if cls.api else []
    return found
