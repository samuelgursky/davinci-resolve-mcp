"""One Resolve write, then the read that shows whether it took.

    verified_write(track_owner, "SetTrackName", "video", 1, "Plates")
    -> {"success": True, "verified": True}                        the new name was read back
    -> {"success": True, "verified": None, "unverified": "..."}   accepted, and the reason it could not be checked
    -> {"success": False, "verified": False, "requested", "observed"}   accepted, and Resolve still has the old value
    -> {"success": False}                                         refused by Resolve

READBACKS holds a row for every write that is made this way: either how it is read back, or one line
saying why Resolve cannot show the result. A write without a row raises, so the question is answered
once, in writing, for each of them.

The read is compared loosely ("24" is 24.0, "1" is True). A value that did change but is not the one
asked for is reported as unverified, not as a failure: Resolve rounds and renames some values.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Union

from . import readback as _stats

logger = logging.getLogger("davinci-resolve-mcp")

_UNREAD = object()

#: Seconds to wait before reading again, when a read says that nothing changed.
_SECOND_LOOKS = (0.1, 0.4)


class Readback(NamedTuple):
    read: Callable[..., Any]                       # (object, *arguments) -> plain data, or None when unreadable
    landed: Callable[..., Optional[bool]]          # (before, after, *arguments) -> True, False, or None: cannot tell


def same_value(wanted: Any, got: Any) -> bool:
    """Equal, allowing for how Resolve hands values back (numbers and booleans as text)."""
    if isinstance(wanted, dict) and isinstance(got, dict):
        return all(key in got and same_value(value, got[key]) for key, value in wanted.items())
    if isinstance(wanted, (list, tuple)) and isinstance(got, (list, tuple)):
        return len(wanted) == len(got) and all(same_value(a, b) for a, b in zip(wanted, got))
    if wanted == got:
        return True
    number, other = _number(wanted), _number(got)
    if number is not None and other is not None:
        return abs(number - other) <= max(1e-3, abs(number) * 1e-4)
    if number is not None or other is not None:
        return False
    plain = (lambda value: "".join(char for char in str(value).casefold() if char.isalnum()) or str(value).strip())
    return plain(wanted) == plain(got)  # "a, b" may come back as "a,b"


def _number(value: Any) -> Optional[float]:
    if isinstance(value, str) and value.strip().casefold() in ("true", "false"):
        return float(value.strip().casefold() == "true")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _plain(value: Any) -> bool:
    """Data Resolve can answer with. A stand-in object or a live handle is not evidence."""
    if isinstance(value, dict):
        return all(_plain(key) and _plain(item) for key, item in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return all(_plain(item) for item in value)
    return value is None or isinstance(value, (str, int, float, bool))


def _read(row: Readback, obj: Any, args: tuple) -> Any:
    try:
        value = row.read(obj, *args)
    except Exception as exc:
        logger.debug("readback failed: %s", exc)
        return _UNREAD
    return value if value is not None and _plain(value) else _UNREAD


def verified_write(obj: Any, method: str, *args: Any) -> Dict[str, Any]:
    """Call `obj.method(*args)` and say what can be said about the result."""
    return checked_write(lambda: getattr(obj, method)(*args), method, obj, *args)


def checked_write(write: Callable[[], Any], method: str, obj: Any, *args: Any) -> Dict[str, Any]:
    """`verified_write` for a call that needs more than the plain call (a page guard, a retry)."""
    row = READBACKS[method]
    if isinstance(row, str):
        return {"success": True, "verified": None, "unverified": row} if write() else {"success": False}
    before = _read(row, obj, args)
    if not write():
        return {"success": False}
    for wait in (*_SECOND_LOOKS, None):
        after, verdict = _read(row, obj, args), None
        if after is not _UNREAD:
            try:
                verdict = row.landed(None if before is _UNREAD else before, after, *args)
            except Exception as exc:
                logger.debug("readback of %s could not be compared: %s", method, exc)
        if verdict is not False or wait is None:
            break
        time.sleep(wait)  # a list can lag behind the change; only a lasting "no change" is a failure
    return report(method, verdict, observed=None if after is _UNREAD else after,
                  requested=[arg for arg in args if _plain(arg)], unread=after is _UNREAD)


def report(method: str, verdict: Optional[bool], *, observed: Any = None, requested: Any = None,
           unread: bool = False) -> Dict[str, Any]:
    """The answer for a write Resolve accepted, given what the read showed."""
    _stats.count_verdict(verdict)
    if verdict:
        return {"success": True, "verified": True}
    if verdict is None:
        why = ("Resolve did not answer the read that would show the result." if unread or observed is None
               else f"Resolve accepted the call and now reports {_short(observed)}, which does not settle "
                    "whether it did what was asked.")
        return {"success": True, "verified": None, "unverified": why}
    logger.warning("%s answered True and the read shows no change", method)
    return {"success": False, "verified": False, "contradiction": True,
            "requested": requested, "observed": observed}


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 120 else text[:117] + "..."


# --- reading ------------------------------------------------------------------

def _ids(handles: Optional[Iterable[Any]]) -> List[str]:
    return [handle.GetUniqueId() for handle in handles or ()]


def _folder_ids(folder: Any) -> List[str]:
    """Ids of a folder and everything under it. Folders only: clip lists are not read."""
    found = [folder.GetUniqueId()]
    for sub in folder.GetSubFolderList() or ():
        found += _folder_ids(sub)
    return found


def _is(*index: int) -> Callable[..., Optional[bool]]:
    """Landed when the read equals the argument at `index` (default: the last)."""
    at = index[0] if index else -1

    def landed(before, after, *args):
        wanted = args[at]
        if same_value(wanted, after):
            if (before == after and isinstance(wanted, str) and isinstance(after, str)
                    and _number(wanted) is None and wanted.strip() != after.strip()):
                return None  # only the spelling differs from what was already there
            return True
        return False if before is not None and before == after else None
    return landed


def _contains(at: int = 0) -> Callable[..., Optional[bool]]:
    return lambda before, after, *args: args[at] in after


def _newly_contains(at: int = 0) -> Callable[..., Optional[bool]]:
    """As `_contains`, but a name that was there before proves nothing."""
    return lambda before, after, *args: None if before and args[at] in before else args[at] in after


def _lacks(at: int = 0) -> Callable[..., Optional[bool]]:
    return lambda before, after, *args: args[at] not in after


def _grew(before, after, *args) -> Optional[bool]:
    size = (lambda value: value if isinstance(value, (int, float)) else len(value))
    return None if before is None else size(after) > size(before)


def _shrank(before, after, *args) -> Optional[bool]:
    size = (lambda value: value if isinstance(value, (int, float)) else len(value))
    return None if before is None else size(after) < size(before)


def _grew_or_unknown(before, after, *args) -> Optional[bool]:
    return True if _grew(before, after) else None


def _moved(before, after, *args) -> Optional[bool]:
    """A change is evidence. No change is not: it may have been there already."""
    return True if before is not None and before != after else None


def _is_cache(before, after, *args) -> Optional[bool]:
    """The getter answers with a boolean, a number or a word, and 'Auto' has no fixed reading."""
    wanted = str(args[-1]).strip().casefold()
    got = str(after).strip().casefold()
    on, off = ("on", "true", "1", "1.0"), ("off", "false", "0", "0.0")
    if wanted == got or (wanted in on and got in on) or (wanted in off and got in off):
        return True
    return False if before == after and wanted in on + off and got in on + off else None


def _timecode(before, after, wanted) -> Optional[bool]:
    plain = (lambda value: str(value).strip().replace(";", ":").replace(".", ":"))
    if plain(after) == plain(wanted):
        return True
    return False if before is not None and before == after else None


# --- markers, flags and marks -------------------------------------------------

def _marker_frames(obj, *args) -> Dict[float, Any]:
    markers = obj.GetMarkers()
    return None if markers is None else {float(frame): marker for frame, marker in markers.items()}


def _marker_added(before, after, frame, *_) -> Optional[bool]:
    if before and float(frame) in before:
        return None  # one was there already, so its presence says nothing
    return float(frame) in after


def _colour_gone(before, after, color, *_) -> bool:
    gone = str(color).casefold()
    return not any(gone in ("all", "", str(marker.get("color", "")).casefold()) for marker in after.values())


def _flag_gone(before, after, color) -> bool:
    return not after if str(color).casefold() in ("all", "") else color not in after


def _marks(obj, *args) -> Optional[Dict[str, Any]]:
    marks = obj.GetMarkInOut()
    return None if marks is None else {str(kind): dict(span) for kind, span in marks.items()}


def _mark_kinds(kind: str) -> tuple:
    return ("video", "audio") if kind in ("all", "", None) else (kind,)


def _marks_set(before, after, mark_in, mark_out, kind="all") -> Optional[bool]:
    spans = [after[name] for name in _mark_kinds(kind) if after.get(name)]
    if not spans:
        return False
    if any(same_value({"in": mark_in, "out": mark_out}, span) for span in spans):
        return True
    # A timeline may report marks from its own start, so compare the length before calling it unchanged.
    moved = before != after or any(same_value(mark_out - mark_in, span.get("out", 0) - span.get("in", 0))
                                   for span in spans)
    return None if before is None or moved else False


def _marks_gone(before, after, kind="all") -> bool:
    return not any(after.get(name) for name in _mark_kinds(kind))


# --- timeline -----------------------------------------------------------------

def _item_count(timeline: Any, kinds=("video", "audio", "subtitle")) -> int:
    return sum(len(timeline.GetItemListInTrack(kind, index) or ())
               for kind in kinds for index in range(1, int(timeline.GetTrackCount(kind) or 0) + 1))


def _placed(timeline, *args) -> int:
    return _item_count(timeline)


def _links(timeline, items, linked) -> List[bool]:
    ids = set(_ids(items))
    return [bool(ids & set(_ids(item.GetLinkedItems()))) for item in items]


def _links_match(before, after, items, linked) -> Optional[bool]:
    if len(after) < 2:
        return None
    wanted = bool(linked) if not isinstance(linked, str) else linked.strip().casefold() in ("true", "1", "yes")
    return all(is_linked is wanted for is_linked in after)


def _keyframes(item, prop, *_) -> List[Any]:
    frames = [item.GetKeyframeAtIndex(prop, index) for index in range(int(item.GetKeyframeCount(prop) or 0))]
    return [frame.get("frame") if isinstance(frame, dict) else frame for frame in frames]


def _has_frame(before, after, prop, frame, *_) -> bool:
    return any(same_value(frame, known) for known in after)


# --- media pool ---------------------------------------------------------------

def _clip_path_key(value: Any) -> str:
    return os.path.normcase(str(value)).replace("\\", "/")


def _clip_paths(pool, clips, *_) -> List[Any]:
    return [clip.GetClipProperty("File Path") for clip in clips]


def _synced(pool, clips, *_) -> List[Optional[bool]]:
    """Whether each clip has synced audio linked; None where Resolve does not say."""
    found = [clip.GetClipProperty("Synced Audio") for clip in clips]
    return [None if value is None else str(value).strip() not in ("", "None", "False", "0", "Off", "No")
            for value in found]


def _newly_synced(before, after, *_) -> Optional[bool]:
    if any(now and not was for was, now in zip(before or (), after)):
        return True
    return None if None in after or any(after) else False  # a link that was there before proves nothing


def _path_is(before: Any, after: Any, path: Any) -> Optional[bool]:
    wanted, got = _clip_path_key(path), _clip_path_key(after)
    if got and (wanted == got or os.path.basename(wanted) == os.path.basename(got)):
        return True if wanted == got else None
    return False if before is not None and before == after and got else None


def _all_in_folder(before, after, clips, folder) -> bool:
    return set(_ids(clips)) <= set(after)


def _relinked(before, after, clips, folder) -> Optional[bool]:
    root = _clip_path_key(folder).rstrip("/") + "/"
    return True if after and all(_clip_path_key(path).startswith(root) for path in after) else None


def _as_many_fewer(before, after, things) -> Optional[bool]:
    if before is None:
        return None
    gone = len(before) - len(after)
    return True if gone >= len(things) else (False if gone <= 0 else None)


def _metadata(clip, key, *value) -> Any:
    """Some fields Resolve takes as metadata are read as clip properties (Reel Name)."""
    if isinstance(key, dict):
        return {name: _metadata(clip, name) for name in key}
    found = clip.GetMetadata(key)
    return found if found not in (None, "") else clip.GetClipProperty(key) or found


def _third_party_metadata(clip, key, *value) -> Any:
    if isinstance(key, dict):
        return {name: clip.GetThirdPartyMetadata(name) for name in key}
    return clip.GetThirdPartyMetadata(key)


def _metadata_is(before, after, key, *value) -> Optional[bool]:
    return _is()(before, after, key if isinstance(key, dict) else value[0])


# --- Fusion -------------------------------------------------------------------

def _point(value: Any) -> Any:
    """A Fusion point as [x, y]: it is written as a list and read as {1: x, 2: y, 3: 0}."""
    if isinstance(value, dict):
        for x, y in ((1, 2), ("1", "2"), (1.0, 2.0)):
            if x in value and y in value:
                return [value[x], value[y]]
    return value


def _input_is(before, after, name, value, *time) -> Optional[bool]:
    return _is()(before, after, _point(value))


def _attrs(obj, attrs) -> Dict[str, Any]:
    found = obj.GetAttrs()
    return None if not isinstance(found, dict) else {key: found.get(key) for key in attrs}


# --- colour -------------------------------------------------------------------

def _version(item, *args) -> Dict[str, Any]:
    return dict(item.GetCurrentVersion())


def _version_is(before, after, name, kind=0) -> bool:
    return after.get("versionName") == name and same_value(kind, after.get("versionType", kind))


def _group_name(item, *args) -> str:
    group = item.GetColorGroup()
    return group.GetName() if group else ""


def _group_is(before, after, group) -> bool:
    return after == group.GetName()


def _lut_is(before, after, index, path) -> Optional[bool]:
    """GetLUT answers with a path relative to the LUT folder."""
    wanted, got = _clip_path_key(path), _clip_path_key(after)
    if got and (wanted.endswith(got) or got.endswith(wanted)):
        return True
    return False if before is not None and before == after else None


def _current_album(gallery, album) -> Any:
    """[same handle, the current album's name, the wanted one's, how many albums have that name]"""
    current = gallery.GetCurrentStillAlbum()
    if current is None:
        return None
    names = [gallery.GetAlbumName(each) for each in gallery.GetGalleryStillAlbums() or ()]
    wanted = gallery.GetAlbumName(album)
    return [current == album, gallery.GetAlbumName(current), wanted, names.count(wanted)]


def _album_matches(before, after, album) -> Optional[bool]:
    same, now, wanted, sharing = after
    if now != wanted:
        return False
    return True if same or sharing == 1 else None  # Resolve may hand out a new handle for the same album


_NO_READ = "Resolve has no call that reads this back."
_PRESET = "Resolve does not say which preset is in use."
_FILE_PRESET = "Resolve does not name the preset it read from the file."
_ANALYSIS = "Resolve starts this work and has no call that reads its result."
_GRADE = "Resolve has no call that reads a grade's values back."

_NEW_OBJECT = "Resolve answered with the new object. Nothing else was read."

_INSERTED = Readback(_placed, _grew_or_unknown)
_SPAN = Readback(_marks, _marks_set)
_FOLDER_LIST = (lambda manager, *args: manager.GetFolderListInCurrentFolder())
_VERSIONS = (lambda item, *args: item.GetVersionNameList(args[-1]))

READBACKS: Dict[str, Union[Readback, str]] = {
    # any object
    "SetName": Readback(lambda obj, *args: obj.GetName(), _is()),
    "SetSetting": Readback(lambda obj, key, value: obj.GetSetting(key), _is()),
    # markers, flags, colours and marks
    "AddMarker": Readback(_marker_frames, _marker_added),
    "UpdateMarkerCustomData": Readback(lambda obj, frame, data: obj.GetMarkerCustomData(frame), _is()),
    "DeleteMarkersByColor": Readback(_marker_frames, _colour_gone),
    "DeleteMarkerAtFrame": Readback(_marker_frames, lambda before, after, frame: float(frame) not in after),
    "DeleteMarkerByCustomData": Readback(_marker_frames, _shrank),
    "AddFlag": Readback(lambda obj, *args: obj.GetFlagList(), _contains()),
    "ClearFlags": Readback(lambda obj, *args: obj.GetFlagList(), _flag_gone),
    "SetClipColor": Readback(lambda obj, color: obj.GetClipColor(), _is()),
    "ClearClipColor": Readback(lambda obj: obj.GetClipColor(), lambda before, after: after == ""),
    "SetMarkInOut": _SPAN,
    "ClearMarkInOut": Readback(_marks, _marks_gone),
    # Resolve and the project manager
    "OpenPage": Readback(lambda resolve, page: resolve.GetCurrentPage(), _is()),
    "OpenFolder": Readback(lambda manager, name: manager.GetCurrentFolder(), _is()),
    "GotoRootFolder": Readback(lambda manager: manager.GetCurrentFolder(), _moved),
    "GotoParentFolder": Readback(lambda manager: manager.GetCurrentFolder(), _moved),
    "DeleteProject": Readback(lambda manager, name: manager.GetProjectListInCurrentFolder(), _lacks()),
    "SaveProject": "Resolve has no call that says whether a project is saved.",
    "SetKeyframeMode": Readback(lambda resolve, mode: resolve.GetKeyframeMode(), _is()),
    "SaveUserPreferencesPreset": Readback(lambda resolve, name: resolve.GetUserPreferencesPresetList(),
                                          _newly_contains()),
    "DeleteUserPreferencesPreset": Readback(lambda resolve, name: resolve.GetUserPreferencesPresetList(), _lacks()),
    "LoadUserPreferencesPreset": _PRESET,
    "SaveLayoutPreset": Readback(lambda resolve, name: resolve.GetLayoutPresetList(), _newly_contains()),
    "DeleteLayoutPreset": Readback(lambda resolve, name: resolve.GetLayoutPresetList(), _lacks()),
    "UpdateLayoutPreset": "Resolve does not show what a layout preset holds.",
    "LoadLayoutPreset": _PRESET,
    "ImportLayoutPreset": _FILE_PRESET,
    "ImportRenderPreset": _FILE_PRESET,
    "ImportBurnInPreset": _FILE_PRESET,
    "ImportUserPreferencesPreset": _FILE_PRESET,
    "SetHighPriority": _NO_READ,
    "DisableBackgroundTasksForCurrentResolveSession": _NO_READ,
    "DeleteBurnInPreset": Readback(lambda resolve, name: resolve.GetBurnInPresetList(), _lacks()),
    "CreateFolder": Readback(_FOLDER_LIST, _newly_contains()),
    "DeleteFolder": Readback(_FOLDER_LIST, _lacks()),
    # project and render
    "SetPreset": _PRESET,
    "RefreshLUTList": _NO_READ,
    "LoadBurnInPreset": _PRESET,
    "ApplyFairlightPresetToCurrentTimeline": _PRESET,
    "InsertAudioToCurrentTrackAtPlayhead": Readback(
        lambda project, *args: _item_count(project.GetCurrentTimeline(), ("audio",)), _grew),
    "AddColorGroup": Readback(lambda project, name: [group.GetName() for group in project.GetColorGroupsList() or ()],
                              _newly_contains()),
    "DeleteColorGroup": Readback(lambda project, group: len(project.GetColorGroupsList() or ()), _shrank),
    "DeleteRenderJob": Readback(lambda project, job: [row.get("JobId") for row in project.GetRenderJobList()],
                                _lacks()),
    "DeleteAllRenderJobs": Readback(lambda project: len(project.GetRenderJobList()),
                                    lambda before, after: after == 0),
    "SetCurrentRenderMode": Readback(lambda project, mode: project.GetCurrentRenderMode(), _is()),
    "StartRendering": "Resolve only said that it started. The render job status shows how it ends.",
    "SetCurrentRenderFormatAndCodec": Readback(
        lambda project, *args: [project.GetCurrentRenderFormatAndCodec()[key] for key in ("format", "codec")],
        lambda before, after, *wanted: _is(0)(before, after, list(wanted))),
    "SetRenderSettings": "Resolve has no call that reads the render settings back.",
    "LoadRenderPreset": _PRESET,
    "SaveAsNewRenderPreset": Readback(lambda project, name: project.GetRenderPresetList(), _newly_contains()),
    "DeleteRenderPreset": Readback(lambda project, name: project.GetRenderPresetList(), _lacks()),
    # timeline
    "SetStartTimecode": Readback(lambda timeline, code: timeline.GetStartTimecode(), _timecode),
    "SetOutputBlanking": Readback(lambda obj, options: obj.GetOutputBlanking(), _is()),
    "AddTrack": Readback(lambda timeline, kind, *args: timeline.GetTrackCount(kind), _grew),
    "DeleteTrack": Readback(lambda timeline, kind, index: timeline.GetTrackCount(kind), _shrank),
    "SetTrackEnable": Readback(lambda timeline, kind, index, on: timeline.GetIsTrackEnabled(kind, index), _is()),
    "SetTrackLock": Readback(lambda timeline, kind, index, on: timeline.GetIsTrackLocked(kind, index), _is()),
    "SetTrackName": Readback(lambda timeline, kind, index, name: timeline.GetTrackName(kind, index), _is()),
    "AutoAlignClips": Readback(lambda timeline, items, *args: [item.GetStart() for item in items], _moved),
    "NormalizeAudioLevel": _NO_READ,
    "SetClipsLinked": Readback(_links, _links_match),
    "ImportIntoTimeline": Readback(lambda timeline, *args: _item_count(timeline), _grew_or_unknown),
    "InsertGeneratorIntoTimeline": _INSERTED,
    "InsertFusionGeneratorIntoTimeline": _INSERTED,
    "InsertFusionCompositionIntoTimeline": _INSERTED,
    "InsertOFXGeneratorIntoTimeline": _INSERTED,
    "InsertTitleIntoTimeline": _INSERTED,
    "InsertFusionTitleIntoTimeline": _INSERTED,
    "CreateFusionClip": _NEW_OBJECT,
    "GrabStill": _NEW_OBJECT,
    "GrabAllStills": _NEW_OBJECT,
    "ConvertTimelineToStereo": _NO_READ,
    "SetVoiceIsolationState": Readback(lambda obj, *args: obj.GetVoiceIsolationState(*args[:-1]), _is()),
    "DetectSceneCuts": "The number of cuts found is not reported, and none may have been there.",
    "AnalyzeDolbyVision": _ANALYSIS,
    # timeline item
    "FlattenMulticam": _NO_READ,
    "SetUseTimelineForOutputBlanking": Readback(lambda item, on: item.GetUseTimelineForOutputBlanking(), _is()),
    "SetSpeed": Readback(lambda item, options: item.GetSpeed(), lambda before, after, options: _is()(
        before, after, {key: value for key, value in options.items() if key in after})
        if any(key in after for key in options) else None),
    "SetFades": Readback(lambda item, options: item.GetFades(), _is()),
    "SetProperty": Readback(lambda item, key, value: item.GetProperty(key), _is()),
    "SetClipEnabled": Readback(lambda item, on: item.GetClipEnabled(), _is()),
    "UpdateSidecar": "The result is a file beside the camera original, which is not read here.",
    "AddKeyframe": Readback(_keyframes, _has_frame),
    "DeleteKeyframe": Readback(_keyframes, lambda *args: not _has_frame(*args)),
    "ModifyKeyframe": Readback(_keyframes, lambda before, after, prop, frame, *_: None),
    "SetKeyframeInterpolation": _NO_READ,
    "AddFusionComp": Readback(lambda item: item.GetFusionCompCount(), _grew),
    "ImportFusionComp": Readback(lambda item, path: item.GetFusionCompCount(), _grew),
    "LoadFusionCompByName": "Resolve does not say which Fusion composition is in use.",
    "DeleteFusionCompByName": Readback(lambda item, name: item.GetFusionCompNameList(), _lacks()),
    "RenameFusionCompByName": Readback(lambda item, *names: item.GetFusionCompNameList(), _newly_contains(1)),
    "SetFusionOutputCache": Readback(lambda item, value: item.GetIsFusionOutputCacheEnabled(), _is_cache),
    "SetColorOutputCache": Readback(lambda item, value: item.GetIsColorOutputCacheEnabled(), _is_cache),
    "AddTake": Readback(lambda item, *args: item.GetTakesCount(), _grew),
    "SelectTakeByIndex": Readback(lambda item, index: item.GetSelectedTakeIndex(), _is()),
    "DeleteTakeByIndex": Readback(lambda item, index: item.GetTakesCount(), _shrank),
    "FinalizeTake": Readback(lambda item: item.GetTakesCount(),
                             lambda before, after: True if not after else (False if before == after else None)),
    # colour
    "SetCDL": _GRADE,
    "CopyGrades": _GRADE,
    "ResetAllNodeColors": _NO_READ,
    "Stabilize": _ANALYSIS,
    "SmartReframe": _ANALYSIS,
    "CreateMagicMask": _ANALYSIS,
    "RegenerateMagicMask": _ANALYSIS,
    "AddVersion": Readback(_VERSIONS, _newly_contains()),
    "LoadVersionByName": Readback(_version, _version_is),
    "RenameVersionByName": Readback(_VERSIONS, _newly_contains(1)),
    "DeleteVersionByName": Readback(_VERSIONS, _lacks()),
    "AssignToColorGroup": Readback(_group_name, _group_is),
    "RemoveFromColorGroup": Readback(_group_name, lambda before, after: after == ""),
    "SetNodeCacheMode": Readback(lambda graph, index, mode: graph.GetNodeCacheMode(index), _is()),
    "SetNodeEnabled": "Resolve has no call that says whether a node is enabled.",
    "SetLUT": Readback(lambda graph, index, path: graph.GetLUT(index), _lut_is),
    "ApplyArriCdlLut": _GRADE,
    "ResetAllGrades": Readback(lambda graph: graph.GetNumNodes(),
                               lambda before, after: False if before is not None and before > 1 and after == before
                               else None),
    # gallery
    "SetAlbumName": Readback(lambda gallery, album, name: gallery.GetAlbumName(album), _is()),
    "SetCurrentStillAlbum": Readback(_current_album, _album_matches),
    "SetLabel": Readback(lambda album, still, label: album.GetLabel(still), _is()),
    "ImportStills": Readback(lambda album, paths: len(album.GetStills() or ()), _grew),
    "DeleteStills": Readback(lambda album, stills: [0] * len(album.GetStills() or ()), _as_many_fewer),
    # media storage and media pool
    "RevealInStorage": "Resolve does not say what its Media Storage page shows.",
    "AddClipMattesToMediaPool": _NO_READ,
    "AddTimelineMattesToMediaPool": _NEW_OBJECT,
    "SetCurrentFolder": Readback(lambda pool, folder: [pool.GetCurrentFolder().GetUniqueId(), folder.GetUniqueId()],
                                 lambda before, after, folder: after[0] == after[1]),
    "DeleteFolders": Readback(lambda pool, folders: _folder_ids(pool.GetRootFolder()), _as_many_fewer),
    "MoveFolders": Readback(lambda pool, folders, target: _ids(target.GetSubFolderList()), _all_in_folder),
    "RefreshFolders": _NO_READ,
    "MoveClips": Readback(lambda pool, clips, target: _ids(target.GetClipList()), _all_in_folder),
    "AutoSyncAudio": Readback(_synced, _newly_synced),
    "CreateStereoClip": _NEW_OBJECT,
    "RelinkClips": Readback(_clip_paths, _relinked),
    "UnlinkClips": _NO_READ,
    "SetSelectedClip": Readback(lambda pool, clip: [clip.GetUniqueId() in _ids(pool.GetSelectedClips())],
                                lambda before, after, clip: after[0]),
    "DeleteClipMattes": Readback(lambda pool, clip, paths: len(pool.GetClipMatteList(clip) or ()), _shrank),
    "ImportFolderFromFile": Readback(lambda pool, *args: _ids(pool.GetCurrentFolder().GetSubFolderList()),
                                     _grew_or_unknown),
    # Fusion: these answer nothing, so the read is the only evidence
    "SetInput": Readback(lambda tool, name, value, *time: _point(tool.GetInput(name, *time)), _input_is),
    "SetAttrs": Readback(_attrs, _is()),
    # media pool item
    "SetMetadata": Readback(_metadata, _metadata_is),
    "SetThirdPartyMetadata": Readback(_third_party_metadata, _metadata_is),
    "SetClipProperty": Readback(lambda clip, key, value: clip.GetClipProperty(key), _is()),
    "LinkFullResolutionMedia": _NO_READ,
    "MonitorGrowingFile": _NO_READ,
    "ReplaceClip": Readback(lambda clip, path: clip.GetClipProperty("File Path"), _path_is),
    "ReplaceClipPreserveSubClip": Readback(lambda clip, path: clip.GetClipProperty("File Path"), _path_is),
    "LinkProxyMedia": Readback(lambda clip, path: clip.GetClipProperty("Proxy Media Path"), _path_is),
    "UnlinkProxyMedia": Readback(lambda clip: clip.GetClipProperty("Proxy Media Path"),
                                 lambda before, after: None if not before else after in ("", "None")),
    "ClearTranscription": _NO_READ,
    "TranscribeAudio": _ANALYSIS,
    "PerformAudioClassification": _ANALYSIS,
    "ClearAudioClassification": _NO_READ,
    "AnalyzeForIntellisearch": _ANALYSIS,
    "AnalyzeForSlate": _ANALYSIS,
}
