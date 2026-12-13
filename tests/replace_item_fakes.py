"""A small editing world for the copy, check, then delete tests.

Every documented-style call is counted in `World.calls`, so a test can state
what an edit costs. `World.faults` names calls that answer False or drop their
write, which is how Resolve reports a failure: it returns, it does not raise.
"""

import itertools
from collections import Counter


class _Counted:
    world = None

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if name[:1].isupper() and callable(value):
            world = object.__getattribute__(self, "world")
            if world is not None:
                world.calls[name] += 1
        return value


class World:
    def __init__(self):
        self.calls = Counter()
        self.faults = {}
        self.ids = itertools.count(1)


class Media(_Counted):
    def __init__(self, world, uid="pool-1", fps="24"):
        self.world, self.uid, self.fps = world, uid, fps

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return f"{self.uid}.mov"

    def GetClipProperty(self, key=None):
        return self.fps if key == "FPS" else None


class Graph(_Counted):
    def __init__(self, world, item):
        self.world, self.item = world, item

    def GetNumNodes(self):
        return self.item.nodes


class Item(_Counted):
    def __init__(self, world, media, start, duration, source=0, *, uid=None, track=("video", 1)):
        self.world, self.media = world, media
        self.uid = uid or f"new-{next(world.ids)}"
        self.start, self.duration, self.source = start, duration, source
        self.track = track
        self.original = uid is not None
        self.props = {"Pan": 0.0, "ZoomX": 1.0, "Opacity": 100.0}
        self.nodes, self.grade = 1, "default"
        self.markers, self.flags, self.color, self.enabled = {}, [], "", True
        self.takes, self.selected = [], 0
        self.links = []
        self.comps = []

    def _fault(self, name):
        """Faults apply to the copies, never to the clip being copied."""
        return self.world.faults.get(name) if not self.original else None

    def GetUniqueId(self):
        return None if self._fault("null_id") else self.uid

    def GetName(self):
        return self.media.uid

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.start + self.duration

    def GetDuration(self):
        return self.duration

    def GetSourceStartFrame(self):
        return self.source

    def GetLeftOffset(self):
        return self.source

    def GetMediaPoolItem(self):
        return self.media

    def GetTrackTypeAndIndex(self):
        return list(self.track)

    def GetLinkedItems(self):
        return list(self.links)

    def GetProperty(self, key=None):
        return dict(self.props) if key is None else self.props.get(key)

    def SetProperty(self, key, value):
        if self._fault("SetProperty") == key:
            return True  # accepted, not stored
        self.props[key] = value
        return True

    def CopyGrades(self, targets):
        if self.world.faults.get("CopyGrades"):
            return False
        for target in targets:
            target.grade, target.nodes = self.grade, self.nodes
        return True

    def GetNodeGraph(self):
        return None if self._fault("GetNodeGraph") else Graph(self.world, self)

    def GetMarkers(self):
        return {k: dict(v) for k, v in self.markers.items()}

    def AddMarker(self, frame, color, name, note, duration, custom=""):
        if self._fault("AddMarker") == frame or frame in self.markers:
            return False
        if self._fault("DropMarker") != frame:
            self.markers[frame] = {"color": color, "name": name, "note": note,
                                   "duration": duration, "customData": custom}
        return True

    def GetFlagList(self):
        return list(self.flags)

    def AddFlag(self, color):
        if self._fault("AddFlag"):
            return False
        self.flags.append(color)
        return True

    def GetClipColor(self):
        return self.color

    def SetClipColor(self, color):
        self.color = color
        return True

    def GetClipEnabled(self):
        return self.enabled

    def SetClipEnabled(self, enabled):
        if not self._fault("SetClipEnabled"):
            self.enabled = enabled
        return True

    def GetFusionCompCount(self):
        return len(self.comps)

    def ExportFusionComp(self, path, index):
        self.world.comp_paths = getattr(self.world, "comp_paths", []) + [path]
        return True

    def ImportFusionComp(self, path):
        if self._fault("ImportFusionComp"):
            return None
        self.comps.append(path)
        return object()

    def GetTakesCount(self):
        return len(self.takes)

    def GetSelectedTakeIndex(self):
        return self.selected

    def GetTakeByIndex(self, index):
        media, start, end = self.takes[index - 1]
        return {"mediaPoolItem": media, "startFrame": start, "endFrame": end}

    def AddTake(self, media, start=None, end=None):
        if self._fault("AddTake"):
            return False
        if not self.takes and self.world.faults.get("auto_take"):
            self.takes.append((self.media, self.source, self.source + self.duration))
        self.takes.append((media, start, end))
        self.selected = len(self.takes)
        return True

    def DeleteTakeByIndex(self, index):
        if self._fault("DeleteTakeByIndex"):
            return False
        self.takes.pop(index - 1)
        if self.selected > index:
            self.selected -= 1
        return True

    def SelectTakeByIndex(self, index):
        if self._fault("SelectTakeByIndex"):
            return False
        self.selected = index
        return True


class Timeline(_Counted):
    def __init__(self, world, video=2, audio=0, start=0):
        self.world, self.start = world, start
        self.tracks = {("video", i + 1): [] for i in range(video)}
        self.tracks.update({("audio", i + 1): [] for i in range(audio)})
        self.deleted = []
        self.delete_faults = []
        self.markers = {}

    def place(self, uid, track, start, duration, media, source=0):
        item = Item(self.world, media, start, duration, source, uid=uid, track=track)
        self.tracks[track].append(item)
        return item

    def ids(self, track):
        return [item.uid for item in self.tracks[track]]

    def GetUniqueId(self):
        return "timeline-1"

    def GetName(self):
        return "Cut"

    def GetSetting(self, key):
        return "24" if key == "timelineFrameRate" else None

    def GetStartFrame(self):
        return self.start

    def GetTrackCount(self, kind):
        return len([1 for t, _ in self.tracks if t == kind])

    def GetItemListInTrack(self, kind, index):
        return sorted(self.tracks.get((kind, index), []), key=lambda i: i.start)

    def GetIsTrackLocked(self, kind, index):
        return False

    def AddTrack(self, kind, options=None):
        self.tracks[(kind, self.GetTrackCount(kind) + 1)] = []
        return True

    def DeleteTrack(self, kind, index):
        self.tracks.pop((kind, index), None)
        return True

    def DeleteClips(self, items, ripple=False):
        fault = self.delete_faults.pop(0) if self.delete_faults else None
        if fault == "refuse":
            return False
        for n, item in enumerate(items):
            if fault == "partial" and n:
                return False
            for rows in self.tracks.values():
                if item in rows:
                    rows.remove(item)
                    self.deleted.append(item.uid)
        return True

    def SetClipsLinked(self, items, linked):
        if self.world.faults.get("SetClipsLinked"):
            return False
        for item in items:
            item.links = [other for other in items if other is not item] if linked else []
        return True


class Pool(_Counted):
    """AppendToTimeline keeps the earlier clip when two overlap."""

    def __init__(self, world, timeline):
        self.world, self.timeline = world, timeline
        self.appends = []
        self.clips = []

    def GetRootFolder(self):
        return self

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return []

    def DeleteTimelines(self, timelines):
        return False

    def AppendToTimeline(self, infos):
        out = []
        for info in infos:
            self.appends.append(dict(info))
            faults = self.world.faults
            if faults.get("append") == len(self.appends):
                return []
            track = ("video" if info.get("mediaType", 1) == 1 else "audio", int(info["trackIndex"]))
            start = int(info["recordFrame"]) + int(faults.get("shift") or 0)
            duration = int(info["endFrame"]) - int(info["startFrame"]) + int(faults.get("length") or 0)
            item = Item(self.world, info["mediaPoolItem"], start, duration,
                        int(info["startFrame"]) + int(faults.get("source") or 0)
                        + faults.get("source_on_append", {}).get(len(self.appends), 0), track=track)
            occupied = any(i.start < start + duration and i.start + i.duration > start
                           for i in self.timeline.tracks[track])
            if occupied:
                item.GetUniqueId = lambda: None
            else:
                self.timeline.tracks[track].append(item)
            out.append(item)
        return out


class Project(_Counted):
    def __init__(self, world, timeline, pool):
        self.world, self.timeline, self.pool = world, timeline, pool

    def GetMediaPool(self):
        return self.pool

    def GetCurrentTimeline(self):
        return self.timeline

    def GetTimelineCount(self):
        return 1

    def GetTimelineByIndex(self, index):
        return self.timeline if index == 1 else None


def world(**kwargs):
    """(world, project, timeline, pool, media) with two empty video tracks."""
    w = World()
    timeline = Timeline(w, **kwargs)
    pool = Pool(w, timeline)
    return w, Project(w, timeline, pool), timeline, pool, Media(w)
