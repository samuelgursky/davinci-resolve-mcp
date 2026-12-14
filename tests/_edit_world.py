"""A small Resolve stand-in for edit-engine tests: one project, real placement rules.

It keeps the rules that decide whether an edit loses material: an exclusive
endFrame, lengths rounded down between frame rates, an item silently dropped
when it would overlap one already there, whole-item deletes, and a current
timeline that receives every append whatever handle the caller holds.
"""

from __future__ import annotations

import itertools

from src.utils.edit_ripple import timeline_length

_ids = itertools.count(1)


class Clip:
    def __init__(self, uid, name=None, fps=24, path=None, sound=True):
        self.uid, self.name, self.fps, self.path, self.sound = uid, name or f"{uid}.mov", fps, path, sound

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return self.name

    def GetClipProperty(self, key=""):
        props = {"FPS": self.fps, "File Path": self.path or f"/media/{self.name}"}
        return props.get(key, "") if key else props


class Item:
    def __init__(self, clip, start, end, source=0, *, fps=24, span=None, name=None, grade=None, uid=None):
        self.clip, self.start, self.end, self.source, self.fps = clip, start, end, source, fps
        self.span = span  # source seconds played; None = the record length, i.e. 100% speed
        self.name = name or (clip.name if clip else "Title")
        self.uid = uid or f"item-{next(_ids)}"
        self.linked = []
        self.grade = grade
        self.props = {}

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return self.name

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end

    def GetDuration(self):
        return self.end - self.start

    def GetMediaPoolItem(self):
        return self.clip

    def GetSourceStartFrame(self):
        return self.source

    def GetSourceEndFrame(self):
        return round(self.GetSourceEndTime() * self.clip.fps) if self.clip else 0

    def GetSourceStartTime(self):
        return self.source / self.clip.fps if self.clip else 0

    def GetSourceEndTime(self):
        span = (self.end - self.start) / self.fps if self.span is None else self.span
        return self.GetSourceStartTime() + span if self.clip else 0

    def GetLinkedItems(self):
        return list(self.linked)

    def CopyGrades(self, targets):
        for target in targets:
            target.grade = self.grade
        return True

    def GetProperty(self, key=None):
        return self.props if key is None else self.props.get(key)

    def SetProperty(self, key, value):
        self.props[key] = value
        return True


def link(*items):
    for item in items:
        item.linked = [other for other in items if other is not item]


class Timeline:
    def __init__(self, name, uid, *, start=0, fps="24"):
        self.name, self.uid, self.start, self.fps = name, uid, start, fps
        self.tracks = {"video": [[]], "audio": [[]], "subtitle": []}
        self.locked = set()
        self.deleted = []
        self.refuse_delete = False

    def put(self, kind, index, *items):
        while len(self.tracks[kind]) < index:
            self.tracks[kind].append([])
        self.tracks[kind][index - 1].extend(items)
        return items[0]

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetStartFrame(self):
        return self.start

    def GetStartTimecode(self):
        return "01:00:00:00"

    def GetEndFrame(self):
        return max([i.end for k in self.tracks.values() for t in k for i in t] or [self.start])

    def GetSetting(self, key=None):
        return self.fps if key == "timelineFrameRate" else None

    def GetTrackCount(self, kind):
        return len(self.tracks[kind])

    def GetItemListInTrack(self, kind, index):
        return list(self.tracks[kind][index - 1])

    def GetIsTrackLocked(self, kind, index):
        return (kind, index) in self.locked

    def AddTrack(self, kind, *_options):
        self.tracks[kind].append([])
        return True

    def DeleteTrack(self, kind, index):
        del self.tracks[kind][index - 1]
        return True

    def SetClipsLinked(self, items, linked):
        link(*items)
        return True

    def DeleteClips(self, items, ripple=False):
        if self.refuse_delete:
            return False
        for track in (t for k in self.tracks.values() for t in k):
            for item in [i for i in track if any(i is other for other in items)]:
                track.remove(item)
                self.deleted.append(item)
        return True

    def layout(self, kind, index):
        """[(start, end, clip id, source start)] sorted: what a viewer would see."""
        return sorted((i.start, i.end, i.clip and i.clip.uid, i.source) for i in self.tracks[kind][index - 1])


class MediaPool:
    def __init__(self, project, clips):
        self.project, self.clips = project, clips
        self.reject = lambda info: False

    def GetRootFolder(self):
        return self

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return []

    def CreateEmptyTimeline(self, name):
        tl = Timeline(name, f"tl-{next(_ids)}", start=self.project.default_start, fps=self.project.fps)
        self.project.timelines.append(tl)
        self.project.current = tl
        return tl

    def AppendToTimeline(self, infos):
        tl = self.project.current
        placed = []
        for info in infos:
            clip = info["mediaPoolItem"]
            length = timeline_length(info["endFrame"] - info["startFrame"], clip.fps, float(tl.fps))
            kinds = {1: ["video"], 2: ["audio"]}.get(info.get("mediaType"), ["video", "audio"])
            for kind in kinds:
                if self.reject(info) or length < 1 or (kind == "audio" and not clip.sound):
                    continue
                index = info.get("trackIndex") or 1
                track = tl.tracks[kind][index - 1]
                start = info["recordFrame"] if info.get("recordFrame") is not None else max(
                    [i.end for i in track] or [tl.start])
                if any(i.start < start + length and i.end > start for i in track):
                    continue  # Resolve drops it and says nothing
                item = Item(clip, start, start + length, info["startFrame"], fps=float(tl.fps))
                track.append(item)
                placed.append(item)
        return placed


class Project:
    def __init__(self, clips, *, fps="24", default_start=0):
        self.fps, self.default_start = fps, default_start
        self.timelines, self.current = [], None
        self.pool = MediaPool(self, clips)

    def add(self, tl):
        self.timelines.append(tl)
        self.current = self.current or tl
        return tl

    def GetName(self):
        return "Show"

    def GetUniqueId(self):
        return "project-1"

    def GetSetting(self, key=None):
        return self.fps if key == "timelineFrameRate" else None

    def GetMediaPool(self):
        return self.pool

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1]

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, tl):
        self.current = tl
        return True


class Resolve:
    def __init__(self, project):
        self.project, self.page = project, "edit"

    def GetProjectManager(self):
        return self

    def GetCurrentProject(self):
        return self.project

    def GetCurrentPage(self):
        return self.page

    def OpenPage(self, page):
        self.page = page
        return True
