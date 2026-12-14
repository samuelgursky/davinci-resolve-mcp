"""A Resolve stand-in built from Blackmagic's own typed stub.

Every object answers only the methods the stub declares, with the number of arguments and
the kinds of argument it declares. Anything else raises, as a bad call does in Resolve, and
is also written to `world.misuse`, so a tool that swallows the exception is still caught.
Unlike a Mock, it cannot say yes to a call Resolve has never had.

The scene: project "Demo", timelines "Cut A" (current) and "Cut B", the bins Master,
Master/Day 1 and Master/Day 2, and clips with ids "clip-1".. and timeline items "item-1"...
"""

from __future__ import annotations

import ast
import inspect
import os
from functools import lru_cache

STUB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "docs", "reference", "DaVinciResolveScript.pyi")

#: Calls the stub leaves out and resolve_scripting_api.txt (or Resolve itself) still has.
LEGACY = '''
class Resolve:
    def GetName(self) -> str: ...
class Project:
    def GetSetting(self, name: str = "") -> dict: ...
    def SetSetting(self, name: str, value: object) -> bool: ...
    def GetPresetList(self) -> list[str]: ...
    def SetPreset(self, presetName: str) -> bool: ...
    def GenerateSpeech(self, speechSettings: dict, timecode: str = "") -> MediaPoolItem: ...
class Timeline:
    def GetSetting(self, name: str = "") -> dict: ...
    def SetSetting(self, name: str, value: object) -> bool: ...
    def DuplicateTimeline(self, timelineName: str = "") -> Timeline: ...
    def AnalyzeDolbyVision(self, timelineItems: list[TimelineItem] = [], analysisType: object = 0) -> bool: ...
class TimelineItem:
    def SetFusionOutputCache(self, cacheValue: object) -> bool: ...
    def GetProperty(self, key: str = "") -> dict: ...
    def SetProperty(self, key: str, value: object) -> bool: ...
'''

#: Lists the typed stub narrows to info dicts; plain clips or paths are just as valid.
_LOOSE_LISTS = {"AppendToTimeline", "CreateTimelineFromClips", "ImportMedia", "AddItemListToMediaPool"}


@lru_cache(maxsize=1)
def stub_classes():
    """{class: ({method: (signature, return annotation)}, {constants})} and the literal aliases."""
    with open(STUB, encoding="utf-8") as handle:
        trees = [ast.parse(handle.read()), ast.parse(LEGACY)]
    aliases, classes = {}, {}
    for tree in trees:
        for node in tree.body:
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Subscript)
                    and getattr(node.value.value, "id", "") == "Literal"):
                aliases[node.targets[0].id] = node.value
            if not isinstance(node, ast.ClassDef) or node.bases:
                continue
            methods, constants = classes.setdefault(node.name, ({}, set()))
            for item in node.body:
                if isinstance(item, ast.AnnAssign):
                    constants.add(item.target.id)
                if not isinstance(item, ast.FunctionDef):
                    continue
                args = item.args.args[1:]
                first_default = len(args) - len(item.args.defaults)
                methods[item.name] = (inspect.Signature([
                    inspect.Parameter(
                        arg.arg, inspect.Parameter.POSITIONAL_ONLY,
                        default=None if i >= first_default else inspect.Parameter.empty,
                        annotation=arg.annotation)
                    for i, arg in enumerate(args)
                ]), item.returns)
    return classes, aliases


@lru_cache(maxsize=1)
def item_properties():
    """The keys TimelineItem.SetProperty takes."""
    with open(STUB, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    return {row.target.id for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "TimelineItemProperties"
            for row in node.body if isinstance(row, ast.AnnAssign)}


class StubObject:
    """One Resolve object. Set `obj.answers[method]` to a value, or a function, to answer with."""

    def __init__(self, world, kind, **state):
        self.world, self.kind, self.answers = world, kind, {}
        self.__dict__.update(state)

    def __dir__(self):
        methods, constants = stub_classes()[0][self.kind]
        return sorted(set(methods) | constants)

    def __repr__(self):
        return f"<{self.kind} object>"

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        methods, constants = stub_classes()[0].get(self.kind, ({}, set()))
        if name in constants:
            return float(sorted(constants).index(name))
        if name not in methods:
            # `getattr(obj, name, None)` is how a tool probes, so only a call is a misuse.
            raise AttributeError(f"Resolve's {self.kind} has no {name}")
        signature, returns = methods[name]

        def call(*args):
            label = f"{self.kind}.{name}"
            self.world.calls.append((label, args))
            try:
                bound = signature.bind(*args)
            except TypeError as exc:
                self.world.refuse(f"{label}: {exc}")
            for key, value in bound.arguments.items():
                note = signature.parameters[key].annotation
                if value is None and signature.parameters[key].default is None:
                    self.world.refuse(f"{label}: {key} was passed as None; leave it out")
                if name in _LOOSE_LISTS and isinstance(value, list):
                    note = None
                if not _fits(value, note):
                    self.world.refuse(f"{label}: {key}={value!r} is not {ast.unparse(note)}")
            if name in self.answers:
                answer = self.answers[name]
                return answer(*args) if callable(answer) else answer
            return _default(self.world, returns)

        return call


def _fits(value, note) -> bool:
    if note is None:
        return True
    if isinstance(note, ast.BinOp):
        return _fits(value, note.left) or _fits(value, note.right)
    if isinstance(note, ast.Subscript):
        outer = note.value.id
        if outer == "Literal":
            options = note.slice.elts if isinstance(note.slice, ast.Tuple) else [note.slice]
            return value in [option.value for option in options]
        if outer == "list":
            return isinstance(value, list) and all(_fits(v, note.slice) for v in value)
        return isinstance(value, dict)
    name = getattr(note, "id", None)
    classes, aliases = stub_classes()
    if name in aliases:
        return _fits(value, aliases[name])
    if name in classes:
        return isinstance(value, StubObject) and value.kind == name
    if name == "str":
        return isinstance(value, str)
    if name == "bool":
        return isinstance(value, bool)
    if name == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name is None or name == "object":
        return True
    # A named alias: float for an enum, or a TypedDict.
    return isinstance(value, (int, float, dict)) and not isinstance(value, bool)


def _default(world, returns):
    if returns is None or isinstance(returns, ast.Constant):
        return None
    if isinstance(returns, ast.BinOp):
        return _default(world, returns.left)
    if isinstance(returns, ast.Subscript):
        outer = returns.value.id
        if outer == "list":
            return [_default(world, returns.slice)]
        return {} if outer == "dict" else ""
    name = returns.id
    if name in stub_classes()[0]:
        return world.one(name)
    return {"bool": True, "str": "text", "int": 1, "float": 1.0}.get(name, {})


class World:
    """The scene, plus what was called on it (`calls`) and what Resolve would refuse (`misuse`)."""

    def __init__(self):
        self.calls, self.misuse, self._shared = [], [], {}
        self.page, self.timecodes = "edit", {}
        self.clips = [self.clip(1, "A001.mov"), self.clip(2, "A002.mov"), self.clip(3, "A003.mov")]
        self.day_1 = self.folder("folder-day-1", "Day 1", self.clips[1:2])
        self.day_2 = self.folder("folder-day-2", "Day 2", self.clips[2:])
        self.master = self.folder("folder-master", "Master", self.clips[:1], [self.day_1, self.day_2])
        self.items = [self.item(i, clip) for i, clip in enumerate(self.clips, 1)]
        self.audio_items = [self.item(9, self.clips[0], track="audio")]
        self.timelines = [self.timeline(1, "Cut A", self.items), self.timeline(2, "Cut B", [])]
        self.current = self.timelines[0]
        self.resolve = self._resolve()

    def refuse(self, message):
        self.misuse.append(message)
        raise TypeError(message)

    def named(self, kind, uid, name, **state):
        obj = StubObject(self, kind, uid=uid, name=name, **state)

        def rename(new):
            obj.name = new
            return True
        obj.answers.update(GetName=lambda: obj.name, GetUniqueId=uid, SetName=rename)
        return obj

    def one(self, kind):
        """The scene's object of this class, for a method whose answer nobody set."""
        if kind == "MediaPoolItem":
            return self.clips[0]
        if kind == "TimelineItem":
            return self.items[0]
        if kind == "Timeline":
            return self.current
        if kind == "Folder":
            return self.day_1
        if kind not in self._shared:
            self._shared[kind] = self.named(kind, f"{kind}-1", f"{kind} 1")
        return self._shared[kind]

    def clip(self, number, name):
        clip = self.named("MediaPoolItem", f"clip-{number}", name)
        properties = {"File Path": f"/media/{name}", "Type": "Video + Audio", "Duration": "00:00:04:00",
                      "FPS": 24.0, "Frames": "96", "Start TC": "01:00:00:00", "Usage": "1", "Start": "0",
                      "End": "95", "Audio Ch": "2"}
        clip.answers.update(
            GetClipProperty=lambda key="": properties.get(key, "") if key else dict(properties),
            SetClipProperty=lambda key, value: properties.update({key: value}) or True,
            GetMediaId=f"media-{number}",
            GetMetadata=lambda key="": "" if key else {}, GetThirdPartyMetadata=lambda key="": "" if key else {},
            GetFlagList=["Blue"], GetClipColor="Orange", GetAudioMapping="{}",
            GetMarkers={10: _marker()}, GetMarkerByCustomData={10: _marker()}, GetMarkerCustomData="tag",
            GetMarkInOut={"video": {"in": 0, "out": 5}})
        return clip

    def folder(self, uid, name, clips=(), subfolders=()):
        folder = self.named("Folder", uid, name)
        folder.answers.update(GetClipList=lambda: list(clips), GetSubFolderList=lambda: list(subfolders),
                              Export=_write_file)
        return folder

    def item(self, number, clip, track="video"):
        item = self.named("TimelineItem", f"item-{number}", clip.name)
        start = 86400 + 96 * (number - 1 if track == "video" else 0)
        properties = {"Pan": 0.0, "Opacity": 100.0, "ZoomX": 1.0}

        def set_property(key, value):
            # Resolve answers False, without raising, for a key or a type it does not know.
            if key not in item_properties() or isinstance(value, str):
                return False
            properties[key] = value
            return True
        item.properties = properties
        item.answers.update(
            GetStart=start, GetEnd=start + 96, GetDuration=96, GetMediaPoolItem=clip, GetType=track.capitalize(),
            GetTrackTypeAndIndex=[track, 1], GetLinkedItems=[],
            GetProperty=lambda key="": properties.get(key) if key else dict(properties),
            SetProperty=set_property,
            GetFlagList=["Blue"], GetClipColor="Orange",
            GetMarkers={10: _marker()}, GetMarkerByCustomData={10: _marker()}, GetMarkerCustomData="tag",
            GetTakeByIndex={"startFrame": 0, "endFrame": 95, "mediaPoolItem": clip},
            GetFusionCompNameList=["Composition 1"], GetVersionNameList=["Version 1"],
            GetCurrentVersion={"versionName": "Version 1", "versionType": 0},
            GetIsFusionOutputCacheEnabled="auto", GetSourceAudioChannelMapping="{}",
            ExportLUT=lambda kind, path: _write_file(path), ExportFusionComp=lambda path, index: _write_file(path))
        return item

    def timeline(self, number, name, items):
        timeline = self.named("Timeline", f"timeline-{number}", name)
        audio = self.audio_items if items else []
        settings = {"timelineFrameRate": "24", "timelineResolutionWidth": "1920",
                    "timelineResolutionHeight": "1080", "timelineDropFrameTimecode": "0"}
        self.timecodes[timeline.uid] = "01:00:00:00"
        tracks = {"video": 1, "audio": 1, "subtitle": 0}

        def add_track(kind, subtype=None):
            tracks[kind] += 1
            return True

        def delete_track(kind, index):
            tracks[kind] -= 1
            return True

        def seek(timecode):
            self.timecodes[timeline.uid] = timecode
            return True
        timeline.answers.update(
            GetStartFrame=86400, GetEndFrame=86400 + 96 * max(1, len(items)), GetStartTimecode="01:00:00:00",
            GetTrackCount=lambda kind: tracks[kind], AddTrack=add_track, DeleteTrack=delete_track,
            GetItemListInTrack=lambda kind, index: list(
                {"video": items, "audio": audio}.get(kind, [])) if index == 1 else [],
            GetCurrentTimecode=lambda: self.timecodes[timeline.uid], SetCurrentTimecode=seek,
            GetSelectedClips=lambda: list(items[:1]),
            GetMediaPoolItem=None, GetIsTrackLocked=False, GetTrackSubType="stereo",
            GetMarkers={10: _marker()}, GetMarkerByCustomData={10: _marker()}, GetMarkerCustomData="tag",
            GetSetting=lambda key="": settings.get(key, "") if key else dict(settings),
            GetSettings=lambda: dict(settings), GetMarkInOut={"video": {"in": 0, "out": 5}},
            DuplicateTimeline=self._duplicate, Export=lambda path, kind, subtype: _write_file(path),
            GetCurrentClipThumbnailImage={"width": 2, "height": 1, "format": "RGB 8 bit", "data": "AAAAAAAA"})
        return timeline

    def _duplicate(self, name="Copy"):
        return self._add_timeline(name)

    def _add_timeline(self, name):
        """Resolve opens the timeline it has just made."""
        self.current = self.timeline(len(self.timelines) + 1, name, [])
        self.timelines.append(self.current)
        return self.current

    def _resolve(self):
        resolve = self.named("Resolve", "resolve", "Resolve")
        manager, project = self.one("ProjectManager"), self.named("Project", "project-1", "Demo")
        pool, gallery, album = self.one("MediaPool"), self.one("Gallery"), self.one("GalleryStillAlbum")
        self._shared["Project"], self.project, self.pool, self.album = project, project, pool, album
        group = self.one("ColorGroup")
        folder = {"now": self.master, "project": project, "projects": "Root"}
        settings = {"timelineFrameRate": "24", "timelineResolutionWidth": "1920",
                    "timelineResolutionHeight": "1080", "timelineDropFrameTimecode": "0",
                    "timelinePlaybackFrameRate": "24"}

        def load(name, *_):
            project.SetName(name)
            return project

        def preset(name, path):
            return _write_file(os.path.join(path, f"{name}.xml"))

        def encrypt(path, options=None):
            options = options or {}
            return _write_file(os.path.join(options.get("OutputFolder", os.path.dirname(path)),
                                            f"{options.get('Name') or 'out'}.dctle"))

        def open_page(page):
            self.page = page
            return True

        def switch(timeline):
            self.current = timeline
            return True

        def enter(target):
            folder["now"] = target
            return True

        def drop(timelines):
            self.timelines = [t for t in self.timelines if t not in timelines]
            return True

        def close(which):
            folder["project"] = None
            return True

        def quick_export(name, options):
            return _write_file(os.path.join(options["TargetDir"], "Demo.mov")) and {
                "JobStatus": "Complete", "CompletionPercentage": 100}

        resolve.answers.update(
            OpenPage=open_page, GetCurrentPage=lambda: self.page, GetCurrentProject=lambda: project,
            GetProductName="DaVinci Resolve Studio", GetVersion=[21, 1, 0, 14, ""], GetVersionString="21.1.0.14",
            ExportLayoutPreset=lambda name, path: _write_file(path),
            ExportRenderPreset=preset, ExportBurnInPreset=preset,
            ExportUserPreferencesPreset=lambda name, path: _write_file(path), ValidateDCTL=None,
            EncryptDCTL=encrypt)
        manager.answers.update(
            LoadProject=load, CreateProject=load, CloseProject=close,
            GetCurrentProject=lambda: folder["project"], GetProjectListInCurrentFolder=["Demo", "Old"],
            GetFolderListInCurrentFolder=["Archive"], GetCurrentFolder=lambda: folder["projects"],
            OpenFolder=lambda name: folder.update(projects=name) or True,
            ExportProject=lambda name, path, stills=True: _write_file(path),
            ArchiveProject=lambda name, path, *rest: _write_file(path),
            GetCurrentDatabase={"DbType": "Disk", "DbName": "Local Database"},
            GetDatabaseList=[{"DbType": "Disk", "DbName": "Local Database"}])
        project.answers.update(
            GetTimelineCount=lambda: len(self.timelines),
            GetTimelineByIndex=lambda i: self.timelines[i - 1] if 0 < i <= len(self.timelines) else None,
            GetCurrentTimeline=lambda: self.current, SetCurrentTimeline=switch,
            GetSetting=lambda key="": settings.get(key, "") if key else dict(settings),
            GetSettings=lambda: dict(settings),
            SetSetting=lambda key, value: settings.update({key: value}) or True,
            GetColorGroupsList=lambda: [group], IsRenderingInProgress=False,
            GetRenderFormats={"QuickTime": "mov"}, GetRenderCodecs={"H.264": "H264"},
            GetAudioRenderFormats={"Wave": "wav"}, GetAudioRenderCodecs={"Linear PCM": "lpcm"},
            GetCurrentRenderFormatAndCodec={"format": "mov", "codec": "H264"},
            GetRenderJobList=[{"JobId": "job-1"}], AddRenderJob="job-1",
            GetRenderPresetList=["ProRes"], GetQuickExportRenderPresets=["H.264 Master"],
            RenderWithQuickExport=quick_export,
            GetRenderJobStatus={"JobStatus": "Ready", "CompletionPercentage": 0},
            GetPresetList=[{"Name": "HD"}], ExportCurrentFrameAsStill=_write_file)
        pool.answers.update(
            GetRootFolder=self.master, GetCurrentFolder=lambda: folder["now"], SetCurrentFolder=enter,
            CreateEmptyTimeline=self._add_timeline, CreateTimelineFromClips=lambda name, clips: self._add_timeline(name),
            ImportTimelineFromFile=lambda path, options=None: self._add_timeline("Imported"),
            DeleteTimelines=drop, ExportMetadata=lambda path, clips=None: _write_file(path),
            AddSubFolder=lambda parent, name: self.folder("folder-new", name),
            AppendToTimeline=lambda rows: self.items[:len(rows)])
        gallery.answers.update(GetAlbumName=lambda which: which.name,
                               SetAlbumName=lambda which, name: setattr(which, "name", name) or True)
        album.answers.update(
            GetLabel="Hero",
            ExportStills=lambda stills, folder_path, prefix, kind: _write_file(os.path.join(folder_path, f"{prefix}.{kind}")))
        self.one("Graph").answers.update(GetNodeLabel="Balance", GetLUT="")
        return resolve


def _marker():
    return {"color": "Blue", "name": "Note", "note": "", "duration": 1, "customData": "tag"}


def _write_file(path, *_):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("exported")
    return True
