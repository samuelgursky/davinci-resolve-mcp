"""The smallest stand-ins an append needs: one clip, one bin, one timeline."""


class ClipStub:
    def __init__(self, unique_id="clip-1", name="source.mov"):
        self.unique_id = unique_id
        self.name = name

    def GetUniqueId(self):
        return self.unique_id

    def GetName(self):
        return self.name


class FolderStub:
    def __init__(self, clips=None):
        self.clips = clips or []

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return []


class TimelineItemStub:
    def __init__(self, unique_id, name):
        self.unique_id = unique_id
        self.name = name

    def GetUniqueId(self):
        return self.unique_id

    def GetName(self):
        return self.name


class TimelineStub:
    def __init__(self):
        self.items = []

    def GetName(self):
        return "Timeline 1"

    def GetUniqueId(self):
        return "timeline-1"

    def GetTrackCount(self, track_type):
        return 1 if track_type == "video" else 0

    def GetItemListInTrack(self, track_type, track_index):
        if track_type == "video" and track_index == 1:
            return list(self.items)
        return []


class ProjectStub:
    def __init__(self, timeline):
        self.timeline = timeline

    def GetCurrentTimeline(self):
        return self.timeline


class MediaPoolStub:
    def __init__(self, root, timeline):
        self.root = root
        self.timeline = timeline

    def GetRootFolder(self):
        return self.root

    def AppendToTimeline(self, clips):
        appended = []
        for index, row in enumerate(clips, start=1):
            clip = row.get("mediaPoolItem") if isinstance(row, dict) else row
            item = TimelineItemStub(f"timeline-item-{index}", clip.GetName())
            self.timeline.items.append(item)
            appended.append(item)
        return appended
