#!/usr/bin/env python3
"""Live round: do the calls that people depend on do what they say in a real Resolve?

    venv/bin/python tests/live_safety_round.py --list
    venv/bin/python tests/live_safety_round.py --run
    venv/bin/python tests/live_safety_round.py --run --only marks,append

It does nothing without --run, and it never starts Resolve. SAVE YOUR WORK FIRST: it saves the open
project, switches to a disposable one made of generated clips, and switches back at the end.

It refuses to begin while a render or playback runs, when the playhead cannot be read, and when the
open project cannot be saved. It works only while its own project (checked by id) is the open one, and
deletes only that project and its own temporary folder. Project, timeline, page and playhead are put
back at the end, also after a failure.

Each check calls the server's tool and compares it with a direct read of the API. Every result is
written at once, one JSON line per check, so a crash of Resolve keeps all lines before it. A step that
does not come back within its limit ends the run; it is never sent again.

Exit codes: 0 all passed or skipped, 1 a check failed, 2 refused to begin, 3 a call did not return,
the run was stopped, or something could not be put back.
"""

from __future__ import annotations

import argparse
import ctypes
import faulthandler
import json
import os
import sys
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.live_ledger import contained_state  # noqa: E402
from src.utils import disposable_project, frame_math, page_lock, playback_guard, resolve_writes  # noqa: E402
from src.utils.bounded_work import run_tree  # noqa: E402
from src.utils.verified_write import same_value  # noqa: E402

PASS, FAIL, SKIPPED = "pass", "fail", "skipped"
OK, FAILED, REFUSED, STOPPED = 0, 1, 2, 3
LIMIT = 60.0
#: Steps that need more time than LIMIT, or in a test less.
LIMIT_OF: Dict[str, float] = {}
SLOW = 300.0
#: How much later the process is ended when not even this script can run, because the
#: library that is stuck keeps Python's lock. Nothing can be put back then.
LAST_RESORT = 60.0
RATE, DROP_RATE = "24", "29.97 DF"


class Refused(RuntimeError):
    """The round did not begin, and nothing was changed."""


class Stop(BaseException):
    """No further call to Resolve. Not an Exception, so that no check takes it for a failed one."""


class Skip(Exception):
    """This check means nothing here; the reason is recorded."""


class ToolError(Exception):
    """A tool answered that it did not do it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


# -- results and time limits ----------------------------------------------------


class Results:
    """One JSON line per check, on the disk before the next check begins."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows: List[Dict[str, Any]] = []
        self._file = open(path, "a", encoding="utf-8", newline="\n")

    def add(self, name: str, expected: Any, got: Any, result: str, why: str, seconds: float) -> None:
        row = {"name": name, "expected": expected, "got": got, "result": result, "why": why,
               "seconds": round(seconds, 3)}
        self.rows.append(row)
        self._file.write(json.dumps(row, default=repr, ensure_ascii=False) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())
        print(f"  {result:<8}{name}" + (f"  ({why})" if why else ""), flush=True)

    def count(self, result: str) -> int:
        return sum(row["result"] == result for row in self.rows)

    def close(self) -> None:
        self._file.close()


class Watch:
    """Does work in a thread of its own and stops waiting when one step takes too long.

    A Resolve call cannot be interrupted, and it may still come back later, in the middle of a tool
    that has more to send. By then the user's project may be open again, so Stop is raised in that
    thread as soon as the call returns.
    """

    def __init__(self, *, stoppable: bool = True) -> None:
        """Not `stoppable`: Ctrl-C does not end it, so that a clean-up is not left half done."""
        self._lock = threading.Lock()
        self._over, self._stoppable = False, stoppable
        self.name, self.expected, self.began, self.limit = "", None, 0.0, LIMIT
        self.error: Optional[BaseException] = None

    def step(self, name: str, expected: Any = None, limit: Optional[float] = None) -> None:
        with self._lock:
            if self._over:
                raise Stop(f"stopped before {name}")
            self.name, self.expected, self.began = name, expected, time.monotonic()
            self.limit = LIMIT_OF.get(name, limit or LIMIT)
            if sys.__stderr__ is not None:
                faulthandler.dump_traceback_later(self.limit + LAST_RESORT, exit=True, file=sys.__stderr__)

    def still_ours(self) -> None:
        with self._lock:
            if self._over:
                raise Stop(f"stopped during {self.name}")

    def run(self, work: Callable[[], Any]) -> bool:
        """Whether the work came to an end. What it raised is in `error`."""
        def job() -> None:
            try:
                work()
            except BaseException as exc:  # handed to the thread that waits
                self.error = exc

        thread = threading.Thread(target=job, name="live-round", daemon=True)
        interrupted = False
        self.began = time.monotonic()
        try:
            thread.start()
            while thread.is_alive():
                try:
                    thread.join(0.05)
                except KeyboardInterrupt:
                    if not self._stoppable:
                        print("still putting things back", flush=True)
                        continue
                    interrupted = True
                    with self._lock:
                        self._over = True  # the step in progress may finish
                if thread.is_alive() and time.monotonic() - self.began > self.limit:
                    with self._lock:
                        self._over = True
                    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(Stop))
                    return False
        finally:
            faulthandler.cancel_dump_traceback_later()
        if interrupted and not isinstance(self.error, Stop):
            self.error = Stop("interrupted")
        return True


def matches(expected: Any, got: Any) -> bool:
    """Equal, allowing for Resolve's numbers and booleans as text. Extra keys in `got` are only shown."""
    if expected == got:
        return True
    return bool(expected) and got is not None and same_value(expected, got)


def one_of(expected: List[Any], got: Any) -> bool:
    return got in expected


def _ser_marks(marks: Any) -> Any:
    """ "no mark" when every span is empty, else the marks themselves."""
    if isinstance(marks, dict) and not any(isinstance(span, dict) and span for span in marks.values()):
        return "no mark"
    return marks


def shape(value: Any) -> str:
    """What kind of answer it is: the difference between None and nothing found."""
    if value in ({}, []):
        return f"empty {type(value).__name__}"
    return type(value).__name__


# -- the open project -----------------------------------------------------------


def uid(thing: Any) -> Optional[str]:
    return resolve_writes.unique_id(thing)


def timelines_of(project: Any) -> List[Any]:
    return [project.GetTimelineByIndex(index) for index in range(1, int(project.GetTimelineCount() or 0) + 1)]


def items_of(timeline: Any, kind: str = "video", track: int = 1) -> List[Any]:
    return sorted(timeline.GetItemListInTrack(kind, track) or [], key=lambda item: item.GetStart())


class Before(NamedTuple):
    """Where the user was, and enough of the project to see that it is the same afterwards."""

    name: str
    project: str
    timeline: Optional[str]
    page: str
    timecode: Optional[str]
    content: Dict[str, Any]


def content_of(project: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"timelines": [uid(timeline) for timeline in timelines_of(project)]}
    timeline = project.GetCurrentTimeline()
    if timeline:
        out["markers"] = len(timeline.GetMarkers() or {})
        out["items"] = {kind: [len(timeline.GetItemListInTrack(kind, track) or [])
                               for track in range(1, int(timeline.GetTrackCount(kind) or 0) + 1)]
                        for kind in ("video", "audio", "subtitle")}
    return out


def look(resolve: Any) -> Before:
    """Where Resolve is, or Refused when this is no moment to switch projects."""
    project = resolve.GetProjectManager().GetCurrentProject()
    name, project_id = (project.GetName(), uid(project)) if project else (None, None)
    if not name or not project_id:
        raise Refused("no project is open, or its name and id cannot be read. Open a project first")
    if project.IsRenderingInProgress() not in (False, 0):
        raise Refused("a render is in progress, or Resolve does not say that none is. Try again when it has finished")
    page = resolve.GetCurrentPage()
    if not page:
        raise Refused("the current page cannot be read, so it could not be put back")
    timeline, timecode = project.GetCurrentTimeline(), None
    if timeline:
        probe = playback_guard.playhead_moving(timeline)
        if probe["playing"]:
            raise Refused("playback is running. Stop it first")
        if probe["playing"] is None:
            raise Refused(f"the playhead cannot be read on the {page} page. Open the Edit page first")
        timecode = probe["timecodes"][0]
    return Before(name, project_id, uid(timeline), page, timecode, content_of(project))


# -- the generated clips ----------------------------------------------------------


class Media(NamedTuple):
    name: str
    rate: str          # for ffmpeg
    fps: float
    timecode: Optional[str]
    audio: bool = True
    reel: Optional[str] = None


SECONDS = 4
CLIPS = (
    Media("film24", "24", 24.0, "01:00:00:00", reel="A001R01"),
    Media("film23976", "24000/1001", 23.976, "01:00:00:00"),
    Media("drop2997", "30000/1001", 29.97, "01:00:00;00"),
    Media("fast5994", "60000/1001", 59.94, "01:00:00;00", audio=False),
    Media("bare25", "25", 25.0, None, audio=False),  # carries no metadata at all
)


def make_media(folder: Path) -> Dict[str, Path]:
    """Generate the clips. ProRes and PCM: every edition reads them on every system."""
    made = {}
    for clip in CLIPS:
        path = folder / f"{clip.name}.mov"
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate={clip.rate}:duration={SECONDS}"]
        if clip.audio:
            command += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={SECONDS}",
                        "-c:a", "pcm_s16le"]
        command += ["-c:v", "prores_ks", "-profile:v", "0", "-pix_fmt", "yuv422p10le"]
        command += ["-timecode", clip.timecode] if clip.timecode else ["-map_metadata", "-1", "-write_tmcd", "0"]
        if clip.reel:
            command += ["-metadata:s:v:0", f"reel_name={clip.reel}"]
        try:
            run_tree([*command, "-n", str(path)], timeout=120, check=True, capture_output=True)
        except FileNotFoundError:
            raise Refused("ffmpeg is not on PATH, and the test clips are made with it") from None
        made[clip.name] = path
    return made


# -- the round ------------------------------------------------------------------


class Round:
    """What a section has at hand: the server, its own project, the clips, and `check`."""

    def __init__(self, server: Any, resolve: Any, scratch: Any, folder: Path, paths: Dict[str, Path],
                 watch: Watch, results: Results, launcher: Any) -> None:
        self.server, self.resolve, self.scratch, self.launcher = server, resolve, scratch, launcher
        self.folder, self.paths, self.watch, self.results = folder, paths, watch, results
        self.clips: Dict[str, Any] = {}

    @property
    def project(self) -> Any:
        return self.scratch.project

    def check(self, name: str, do: Callable[[], Any], expected: Any, *, same: Callable[[Any, Any], bool] = matches,
              limit: Optional[float] = None, explain: Optional[Callable[[Any], str]] = None) -> Any:
        """Do it, compare, write the line. Returns what came back, None when it raised."""
        self.watch.step(name, expected, limit)
        began, got, why = time.monotonic(), None, ""
        try:
            got = do()
            result = PASS if same(expected, got) else FAIL
            if result == FAIL and explain:
                why = explain(got)
        except Skip as exc:
            result, why = SKIPPED, str(exc)
        except Exception as exc:
            result, why = FAIL, f"{type(exc).__name__}: {exc}"
        self.watch.still_ours()
        self.results.add(name, expected, got, result, why, time.monotonic() - began)
        return got

    def measure(self, name: str, do: Callable[[], Any]) -> Any:
        """A fact nobody has settled: any answer passes, and the answer is the result."""
        return self.check(name, do, "any answer: this is a measurement", same=lambda expected, got: True)

    def gave_up(self, name: str, exc: Exception) -> None:
        """The line for the rest of a section that could not go on."""
        self.watch.still_ours()
        self.results.add(f"{name}: the rest", "it runs to its end", None, SKIPPED if isinstance(exc, Skip) else FAIL,
                         f"{type(exc).__name__}: {exc}", 0)

    def must_be_ours(self) -> None:
        self.watch.still_ours()
        if not self.scratch.is_current():
            raise Stop("the disposable project is no longer the open one, so nothing more was sent")

    def tool(self, tool: str, action: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """Call a tool of the server, confirming when it asks. Raises ToolError for an error answer."""
        self.must_be_ours()
        call = getattr(self.server, tool)
        answer = call(action, dict(params or {}))
        if isinstance(answer, dict) and answer.get("status") == "confirmation_required":
            self.must_be_ours()
            answer = call(action, {**(params or {}), "confirm_token": answer["confirm_token"]})
        if isinstance(answer, dict) and (answer.get("error") or answer.get("success") is False):
            error = answer.get("error")
            detail = error if isinstance(error, dict) else {"message": str(error or "success is false")}
            raise ToolError(str(detail.get("code") or "NO_SUCCESS"), f"{detail.get('message')}"
                            + (f" {answer['differences']}" if answer.get("differences") else ""))
        return answer

    def says(self, tool: str, action: str, params: Optional[Dict[str, Any]] = None) -> Tuple[str, Any]:
        """("ok" or the error code, what it said about `verified`)."""
        try:
            return "ok", self.tool(tool, action, params).get("verified")
        except ToolError as exc:
            return exc.code, None

    def setter(self, name: str, tool: str, action: str, params: Dict[str, Any], read: Callable[[], Any],
               wanted: Any) -> None:
        """A write has to be there when read directly, and the tool has to say so."""
        def do() -> Dict[str, Any]:
            said, verified = self.says(tool, action, params)
            return {"tool": said, "reads": read(), "verified": verified}

        def explain(got: Dict[str, Any]) -> str:
            there = matches(wanted, got["reads"])
            if there and got["tool"] == "WRITE_NOT_APPLIED":
                return "false alarm: the write worked and the tool says it did not"
            return ("the write worked and the tool reports an error" if there else
                    "the tool reports success and the value is not there" if got["tool"] == "ok" else "not written")

        self.check(name, do, {"tool": "ok", "reads": wanted}, explain=explain)

    # what the sections share

    def page(self, name: str) -> None:
        self.tool("resolve_control", "open_page", {"page": name})

    def clip_id(self, name: str) -> str:
        return self.clips[name].GetUniqueId()

    def timeline(self, name: str, rate: str = RATE) -> Any:
        """A new, current, empty timeline at this rate. Skip when this build cannot make one."""
        self.watch.step(f"make the timeline {name!r}")
        made = self.tool("media_pool", "create_timeline", {"name": name, "if_exists": "fail"})
        timeline = self.project.GetCurrentTimeline()
        if uid(timeline) != made["id"]:
            self.tool("timeline", "set_current", {"id": made["id"]})
            timeline = self.project.GetCurrentTimeline()
        drop = rate.endswith("DF")

        def right() -> bool:
            fps = frame_math.parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
            return (fps is not None and abs(fps - frame_math.parse_frame_rate(rate)) < 0.01
                    and bool(frame_math.timeline_drop_frame(timeline, fps)) == drop)

        if not right():
            self.says("timeline", "set_setting", {"name": "useCustomSettings", "value": "1"})
            self.says("timeline", "set_setting", {"name": "timelineFrameRate", "value": rate})
            if not right() and drop:
                self.says("timeline", "set_setting", {"name": "timelineFrameRate", "value": rate.split()[0]})
                self.says("timeline", "set_setting", {"name": "timelineDropFrameTimecode", "value": "1"})
        if not right():
            raise Skip(f"no timeline at {rate} could be made here: it reads "
                       f"{timeline.GetSetting('timelineFrameRate')!r}. Run again with --project-rate {rate!r}")
        return timeline

    def put(self, clip: str, offset: int, start: int = 0, end: int = 48, **row: Any) -> Any:
        """Append source frames [start, end) at `offset` frames from the timeline start."""
        return self.tool("media_pool", "append_to_timeline", {"clip_infos": [{
            "clip_id": self.clip_id(clip), "start_frame": start, "end_frame": end, "record_frame": offset,
            "track_index": 1, **row}]})

    def layout(self, timeline: Any, kind: str = "video", track: int = 1) -> List[List[int]]:
        """[frames from the timeline start, length] of each item."""
        origin = timeline.GetStartFrame()
        return [[round(item.GetStart() - origin), round(item.GetDuration())]
                for item in items_of(timeline, kind, track)]


SECTIONS: Dict[str, Callable[[Round], None]] = {}
#: Never part of a run that does not name them, and only after the user's project is back.
ASK_FOR: Dict[str, Callable[[Round], None]] = {}


def section(function: Callable[[Round], None]) -> Callable[[Round], None]:
    SECTIONS[function.__name__] = function
    return function


def content_kind(path: Path) -> Dict[str, Any]:
    """What an exported file really is, and its text when it has one."""
    head = path.read_bytes()[:8]
    if head.startswith(b"PK"):
        with zipfile.ZipFile(path) as archive:
            return {"kind": "zip" if any(name.endswith(".xml") for name in archive.namelist()) else "zip without xml"}
    if head.startswith(b"\x89PNG"):
        return {"kind": "png"}
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".otio":
        return {"kind": json.loads(text).get("OTIO_SCHEMA", "").split(".")[0], "text": text}
    return {"kind": "edl" if text.lstrip().startswith("TITLE:") else
            "fcpxml" if "<fcpxml" in text else "xmeml" if "<xmeml" in text else "unknown", "text": text}


@section
def exports(r: Round) -> None:
    """Every kind of file this server asks Resolve to write."""
    r.page("edit")
    timeline = r.timeline("Round exports")
    r.put("film24", 0, media_type=1)
    r.put("bare25", 60, media_type=1)
    names = [Path(item.GetMediaPoolItem().GetClipProperty("File Path")).stem for item in items_of(timeline)]
    folder = r.folder / "exports"
    folder.mkdir()

    def write(kind: str, suffix: str) -> Dict[str, Any]:
        answer = r.tool("timeline", "export_timeline_checked", {"path": str(folder / f"cut{suffix}"), "format": kind})
        found = content_kind(Path(answer["primary_file"]))
        text = found.pop("text", None)
        return found if text is None else {**found, "clips": [name for name in names if name.lower() in text.lower()]}

    for kind, suffix, wanted in (("drt", ".drt", {"kind": "zip"}),
                                 ("fcpxml", ".fcpxml", {"kind": "fcpxml", "clips": names}),
                                 ("fcp7xml", ".xml", {"kind": "xmeml", "clips": names}),
                                 ("edl", ".edl", {"kind": "edl", "clips": names}),
                                 ("otio", ".otio", {"kind": "Timeline", "clips": names})):
        r.check(f"exports: {kind}", lambda: write(kind, suffix), wanted, limit=SLOW)

    def project_file() -> Dict[str, Any]:
        path = folder / "project.drp"
        r.tool("project_manager", "save")  # the export is made from what is saved
        r.tool("project_manager", "export_project", {"name": r.scratch.name, "path": str(path)})
        return content_kind(path)

    def still() -> Dict[str, Any]:
        path = folder / "frame.png"
        r.tool("project_settings", "export_frame_as_still", {"path": str(path)})
        return content_kind(path)

    def gallery_still() -> Dict[str, Any]:
        try:
            answer = r.tool("gallery_stills", "grab_and_export",
                            {"folder_path": str(folder / "stills"), "prefix": "round", "format": "png"})
        except ToolError as exc:
            if "Gallery panel" in str(exc):
                raise Skip("the Gallery panel is not open on the Color page") from exc
            raise
        return {"files": sorted(Path(row["name"]).suffix for row in answer["files"])}

    r.check("exports: drp", project_file, {"kind": "zip"}, limit=SLOW)
    r.tool("timeline_markers", "set_current_timecode", {"timecode": timeline.GetStartTimecode()})
    r.check("exports: the frame in the viewer", still, {"kind": "png"})
    r.page("color")
    r.check("exports: a gallery still and its grade", gallery_still, {"files": [".drx", ".png"]}, limit=SLOW)
    r.page("edit")


@section
def metadata(r: Round) -> None:
    """What Resolve answers when there is nothing to answer. Reads only."""
    timeline = r.timeline("Round metadata")
    r.put("bare25", 0, media_type=1)
    r.says("timeline", "add_track", {"track_type": "video"})
    bare, item = r.clips["bare25"], items_of(timeline)[0]
    some, none = ["empty dict", "dict"], ["empty list"]
    r.check("metadata: GetMetadata() on a clip without metadata", lambda: shape(bare.GetMetadata()), some, same=one_of)
    r.check("metadata: get_metadata on it", lambda: shape(
        r.tool("media_pool_item", "get_metadata", {"clip_id": r.clip_id("bare25")}).get("metadata")), some, same=one_of)
    r.check("metadata: items of an empty track", lambda: shape(timeline.GetItemListInTrack("video", 2)), none, same=one_of)
    r.check("metadata: get_items on it", lambda: r.tool(
        "timeline", "get_items", {"track_type": "video", "index": 2}).get("items"), [])
    r.measure("metadata: items of a track that is not there", lambda: shape(timeline.GetItemListInTrack("video", 99)))
    r.measure("metadata: items of a subtitle track that is not there",
              lambda: shape(timeline.GetItemListInTrack("subtitle", 1)))
    r.check("metadata: GetLinkedItems() of a clip without links", lambda: shape(item.GetLinkedItems()), none, same=one_of)
    r.check("metadata: GetMarkers() without markers", lambda: shape(timeline.GetMarkers()), some[:1], same=one_of)
    # Measured on 19.1.3.7: a dict of empty spans, not an empty dict. What matters is that no mark is in it.
    r.check("metadata: GetMarkInOut() without marks", lambda: _ser_marks(timeline.GetMarkInOut()), "no mark",
            same=lambda expected, got: got == expected)
    r.check("metadata: GetProperty() without a key", lambda: shape(item.GetProperty()), some[1:], same=one_of)
    for name, thing in (("bin", r.project.GetMediaPool().GetRootFolder()), ("timeline", timeline), ("clip", bare),
                        ("timeline item", item)):
        r.check(f"metadata: the id of a {name} is there and stays",
                lambda: bool(uid(thing)) and uid(thing) == uid(thing), True)
    r.measure("metadata: reel name of the clip that has one", lambda: r.clips["film24"].GetClipProperty("Reel Name"))


#: One value for each property that the inspector has, all different from the default.
PROPERTIES = {
    "Pan": 12.5, "Tilt": -7.5, "ZoomX": 1.25, "ZoomY": 1.25, "RotationAngle": 5.0, "AnchorPointX": 10.0,
    "AnchorPointY": 10.0, "Pitch": 0.1, "Yaw": 0.1, "FlipX": True, "FlipY": True, "CropLeft": 10.0,
    "CropRight": 10.0, "CropTop": 10.0, "CropBottom": 10.0, "CropSoftness": 5.0, "CropRetain": True,
    "DynamicZoomEase": 1, "CompositeMode": 1, "Opacity": 50.0, "Distortion": 0.1, "RetimeProcess": 2,
    "MotionEstimation": 2, "Scaling": 1, "ResizeFilter": 1,
}


@section
def setters(r: Round) -> None:
    """Common writes, each read back by the tool and then directly."""
    r.page("edit")
    timeline = r.timeline("Round setters")
    r.put("film24", 0, media_type=1)
    item, clip, project = items_of(timeline)[0], r.clips["film24"], r.project
    at, of_clip = {"timeline_item_id": uid(item)}, {"clip_id": uid(clip)}
    for key, value in PROPERTIES.items():
        r.setter(f"setters: item {key}", "timeline_item", "set_property", {**at, "key": key, "value": value},
                 lambda: item.GetProperty(key), value)
    for enabled in (False, True):
        r.setter(f"setters: item enabled {enabled}", "timeline_item", "set_clip_enabled", {**at, "enabled": enabled},
                 item.GetClipEnabled, enabled)
    r.setter("setters: item colour", "timeline_item_markers", "set_clip_color", {**at, "color": "Orange"},
             item.GetClipColor, "Orange")
    r.setter("setters: item flag", "timeline_item_markers", "add_flag", {**at, "color": "Red"}, item.GetFlagList, ["Red"])
    r.setter("setters: item flags cleared", "timeline_item_markers", "clear_flags", {**at, "color": "Red"},
             item.GetFlagList, [])
    r.setter("setters: clip colour", "media_pool_item", "set_clip_color", {**of_clip, "color": "Teal"},
             clip.GetClipColor, "Teal")
    for key, value in (("Scene", "12A"), ("Comments", "made by the live round")):
        r.setter(f"setters: clip metadata {key}", "media_pool_item", "set_metadata",
                 {**of_clip, "key": key, "value": value}, lambda: clip.GetMetadata(key), value)
    if "SetName" in dir(clip):
        r.setter("setters: clip name", "media_pool_item", "set_name", {**of_clip, "name": "Round clip"},
                 clip.GetName, "Round clip")
    else:  # MediaPoolItem.SetName arrived in 20.2: the tool has to refuse, and nothing changes
        named = clip.GetName()
        r.check("setters: clip name, refused before 20.2", lambda: {
            "tool": r.says("media_pool_item", "set_name", {**of_clip, "name": "Round clip"})[0] != "ok",
            "reads": clip.GetName()}, {"tool": True, "reads": named})
    r.setter("setters: track name", "timeline", "set_track_name", {"track_type": "video", "index": 1, "name": "Plates"},
             lambda: timeline.GetTrackName("video", 1), "Plates")
    for on in (False, True):
        r.setter(f"setters: track enabled {on}", "timeline", "set_track_enable",
                 {"track_type": "video", "index": 1, "enabled": on}, lambda: timeline.GetIsTrackEnabled("video", 1), on)
    for on in (True, False):
        r.setter(f"setters: track locked {on}", "timeline", "set_track_lock",
                 {"track_type": "video", "index": 1, "locked": on}, lambda: timeline.GetIsTrackLocked("video", 1), on)
    r.setter("setters: timeline name", "timeline", "set_name", {"name": "Round renamed"}, timeline.GetName, "Round renamed")
    for key, value in (("timelineResolutionWidth", "1280"), ("timelineResolutionHeight", "720"), ("superScale", 2), ("superScale", 1),
                       ("colorScienceMode", "davinciYRGBColorManagedv2"), ("colorScienceMode", "davinciYRGB")):
        r.setter(f"setters: project {key} {value}", "project_settings", "set_setting", {"name": key, "value": value},
                 lambda: project.GetSetting(key), value)
    r.page("color")
    node = {**at, "source": "item", "node_index": 1}
    r.setter("setters: node cache", "graph", "set_node_cache", {**node, "cache_value": 1},
             lambda: item.GetNodeGraph().GetNodeCacheMode(1), 1)
    r.check("setters: node switched off and on", lambda: [r.says("graph", "set_node_enabled", {
        **node, "enabled": on})[0] for on in (False, True)], ["ok", "ok"])
    r.page("edit")
    # The project is known by its name and id, so the new name has to be noted as soon as it is there.
    for name in (f"{r.scratch.name}_renamed", r.scratch.name):
        def read() -> str:
            if uid(project) == r.scratch.uid:
                r.scratch.name = project.GetName()
            return r.scratch.name
        r.setter(f"setters: project name{' back' if not name.endswith('_renamed') else ''}", "project_settings",
                 "set_name", {"name": name}, read, name)


@section
def append(r: Round) -> None:
    """Every source rate on a 24 and on a drop-frame timeline: append, copy, insert."""
    r.page("edit")
    for rate in (RATE, DROP_RATE):
        each_rate(r, f"append: on {rate}", lambda: append_at(r, rate))


def each_rate(r: Round, name: str, do: Callable[[], None]) -> None:
    """A rate this build cannot make is one line, and the other rate still runs."""
    try:
        do()
    except Exception as exc:
        r.gave_up(name, exc)


def append_at(r: Round, rate: str) -> None:
    fps = frame_math.parse_frame_rate(rate)
    timeline = r.timeline(f"Round append {rate.replace('.', '')}", rate)
    for index, clip in enumerate(CLIPS):
        offset, long = index * 200, frame_math.timeline_length(48, clip.fps, fps)

        def landed() -> Dict[str, Any]:
            r.put(clip.name, offset, 12, 60)
            found = [item for item in items_of(timeline) if item.GetStart() - timeline.GetStartFrame() == offset]
            return {"items": len(found), "length": found[0].GetDuration() if found else None,
                    "left offset": found[0].GetLeftOffset() if found else None,
                    "linked": len(found[0].GetLinkedItems() or []) if found else None}

        r.check(f"append: {clip.name} on {rate}", landed,
                {"items": 1, "length": long, "linked": 1 if clip.audio else 0,
                 **({"left offset": 12} if clip.fps == fps else {})})
    before = r.layout(timeline)
    r.says("timeline", "add_track", {"track_type": "video"})
    ids = [uid(item) for item in items_of(timeline)]
    r.check(f"append: copies of all of them on V2 at {rate}", lambda: (r.tool(
        "timeline", "duplicate_clips", {"clip_ids": ids, "target_track_index": 2, "placement": "same_time"}),
        r.layout(timeline, track=2))[1], before)
    origin, far = timeline.GetStartFrame(), 1200
    r.check(f"append: a range copied behind the rest at {rate}", lambda: (r.tool("timeline", "copy_range", {
        "start_frame": origin, "end_frame": origin + 400, "record_frame": origin + far, "track_types": ["video"]}),
        [row for row in r.layout(timeline) if row[0] >= far])[1],
        [[start + far, long] for start, long in before if start < 400])

    timeline = r.timeline(f"Round insert {rate.replace('.', '')}", rate)
    at = 0
    for _ in range(3):  # end to end, so that the insert has something to push
        r.put("film24", at, media_type=1)
        at += r.layout(timeline)[-1][1]
    before, gap = r.layout(timeline), frame_math.timeline_length(48, 59.94, fps)
    wanted = [before[0], [before[1][0], gap], *([start + gap, long] for start, long in before[1:])]
    r.check(f"append: a 59.94 clip inserted at {rate}", lambda: (r.tool("timeline", "ripple_insert", {
        "clip_infos": [{"clip_id": r.clip_id("fast5994"), "start_frame": 0, "end_frame": 48, "track_index": 1,
                        "media_type": 1}],
        "record_frame": before[1][0], "dry_run": False}), r.layout(timeline))[1], wanted, limit=SLOW)


@section
def marks(r: Round) -> None:
    """Timecode, markers and in and out points at the start, around a minute, and at the end."""
    r.page("edit")
    for rate in (RATE, DROP_RATE):
        each_rate(r, f"marks: on {rate}", lambda: marks_at(r, rate))


def same_label(expected: Any, got: Any) -> bool:
    return str(expected).replace(";", ":") == str(got).replace(";", ":")


def marks_at(r: Round, rate: str) -> None:
    fps, drop = frame_math.parse_frame_rate(rate), rate.endswith("DF")
    timeline = r.timeline(f"Round marks {rate.replace('.', '')}", rate)
    origin = timeline.GetStartFrame()

    def label(offset: int) -> Optional[str]:
        return frame_math.frames_to_timecode(origin + offset, fps, drop_frame=drop)

    # Drop-frame skips two labels at each minute except the tenth, so both sides of both are asked.
    minute = frame_math.timecode_to_frames("00:01:00:02" if drop else "00:01:00:00", fps, drop_frame=drop)
    ten = frame_math.timecode_to_frames("00:10:00:00", fps, drop_frame=drop)
    for offset in (0, minute - 10, ten - 10):
        r.put("film24", offset, media_type=1)
    last = timeline.GetEndFrame() - origin - 1
    r.check(f"marks: the start timecode at {rate}", timeline.GetStartTimecode, label(0), same=same_label)
    spots = {"the start": 0, "the last frame of a minute": minute - 1, "the next minute": minute,
             "the last frame of ten minutes": ten - 1, "ten minutes": ten, "the end": last}
    for where, offset in spots.items():
        r.check(f"marks: the playhead to {where} at {rate}", lambda: (r.tool(
            "timeline_markers", "set_current_timecode", {"timecode": label(offset)}),
            timeline.GetCurrentTimecode())[1], label(offset), same=same_label)

        def marker() -> Dict[str, Any]:
            r.tool("timeline_markers", "add", {"color": "Blue", "name": where, "custom_data": f"round-{offset}"})
            found = {float(frame): row for frame, row in (timeline.GetMarkers() or {}).items()}
            return {key: found.get(float(offset), {}).get(key) for key in ("name", "customData", "color")}

        r.check(f"marks: a marker at the playhead, {where} at {rate}", marker,
                {"name": where, "customData": f"round-{offset}", "color": "Blue"})
    for where, (first, out) in {"the start": (0, 10), "the middle": (minute, minute + 20), "the end": (last - 10, last)}.items():
        r.setter(f"marks: in and out at {where} at {rate}", "timeline", "set_mark_in_out",
                 {"mark_in": first, "mark_out": out}, lambda: (timeline.GetMarkInOut() or {}).get("video"),
                 {"in": first, "out": out})
    r.setter(f"marks: in and out cleared at {rate}", "timeline", "clear_mark_in_out", {}, timeline.GetMarkInOut, {})
    r.setter(f"marks: custom data changed at {rate}", "timeline_markers", "update_custom_data",
             {"frame": minute, "custom_data": "changed"}, lambda: timeline.GetMarkerCustomData(minute), "changed")

    def without() -> List[float]:
        r.tool("timeline_markers", "delete_at_frame", {"frame": minute})
        return sorted(float(frame) for frame in timeline.GetMarkers() or {})

    r.check(f"marks: only the named marker is deleted at {rate}", without,
            sorted(float(offset) for offset in spots.values() if offset != minute))


@section
def copy_delete(r: Round) -> None:
    """Move clips (copy, check, then delete) and see that only the sources are gone."""
    r.page("edit")
    timeline = r.timeline("Round move")
    for offset in (0, 100, 200):
        r.put("film24", offset, media_type=1)
    r.says("timeline", "add_track", {"track_type": "video"})
    graded, plain, stays = items_of(timeline)
    at = {"timeline_item_id": uid(graded)}
    r.tool("timeline_item", "set_property", {**at, "key": "ZoomX", "value": 1.5})
    r.page("color")
    r.tool("timeline_item_color", "set_cdl", {**at, "cdl": {
        "NodeIndex": 1, "Slope": [1.2, 1.0, 0.9], "Offset": [0.0, 0.0, 0.0], "Power": [1.0, 1.0, 1.0], "Saturation": 0.8}})
    r.page("edit")
    nodes = graded.GetNodeGraph().GetNumNodes()
    stays_id = uid(stays)

    def moved() -> Dict[str, Any]:
        r.tool("timeline", "move_clips", {"clip_ids": [uid(graded), uid(plain)], "target_track_index": 2,
                                          "placement": "same_time", "copy_properties": ["transform", "grades"]})
        on_two = items_of(timeline, track=2)
        return {"left on V1": [uid(item) for item in items_of(timeline)], "on V2": r.layout(timeline, track=2),
                "zoom": on_two[0].GetProperty("ZoomX") if on_two else None,
                "nodes": on_two[0].GetNodeGraph().GetNumNodes() if on_two else None}

    r.check("copy_delete: two clips moved to V2", moved,
            {"left on V1": [stays_id], "on V2": [[0, 48], [100, 48]], "zoom": 1.5, "nodes": nodes}, limit=SLOW)

    def deleted() -> Dict[str, Any]:
        r.tool("timeline", "delete_clips", {"clip_ids": [uid(items_of(timeline, track=2)[-1])]})
        return {"V1": r.layout(timeline), "V2": r.layout(timeline, track=2)}

    r.check("copy_delete: one clip deleted", deleted, {"V1": [[200, 48]], "V2": [[0, 48]]})

    def occupied() -> Dict[str, Any]:
        said = "ok"
        try:
            r.put("bare25", 200, media_type=1)
        except ToolError as exc:
            said = exc.code
        return {"V1": [uid(item) for item in items_of(timeline)], "tool": said}

    r.check("copy_delete: a clip appended where one is leaves that one alone", occupied, {"V1": [stays_id]})


@section
def edits(r: Round) -> None:
    """Slip, swap and a move with sound at another rate: each copy is checked before its original goes."""
    r.page("edit")
    timeline = r.timeline("Round edits")
    for offset in (0, 100, 200):
        r.put("film24", offset, 12, 60, media_type=1)
    first, middle, last = items_of(timeline)
    tracks = int(timeline.GetTrackCount("video") or 0)

    def slipped() -> Dict[str, Any]:
        r.tool("timeline", "replace_source_range", {"timeline_item_id": uid(first), "slip_frames": 6})
        items = items_of(timeline)
        return {"V1": r.layout(timeline), "in": items[0].GetLeftOffset() if items else None,
                "neighbours": [uid(item) for item in items[1:]],
                "tracks": int(timeline.GetTrackCount("video") or 0)}

    r.check("edits: a slip of 6 frames", slipped,
            {"V1": [[0, 48], [100, 48], [200, 48]], "in": 18, "neighbours": [uid(middle), uid(last)], "tracks": tracks},
            limit=SLOW)

    def swapped() -> Dict[str, Any]:
        from src.utils import edit_engine, edit_inventory

        first, middle, last = items_of(timeline)  # the slip made the first one anew
        root = r.folder / "plans"
        root.mkdir(exist_ok=True)
        reading = edit_inventory.read_state(timeline)
        plan = edit_engine.save_plan(str(root), {  # as plan_swap writes it: absolute frames, the pool clip's id
            "kind": "swap", "timeline_name": timeline.GetName(), "timeline_fps": 24.0,
            "item": {"timeline_start_frame": round(middle.GetStart()), "timeline_end_frame": round(middle.GetEnd()),
                     "track_index": 1, "item_name": middle.GetName(), "media_ref": r.clip_id("film24")},
            "alternates": [{"resolve_clip_id": r.clip_id("bare25"), "clip_name": "bare25.mov",
                            "source_frame_range": [10, 58]}],
            **edit_inventory.binding(timeline, reading)})
        r.tool("edit_engine", "execute_swap", {"plan_id": plan["plan_id"], "alternate_index": 0,
                                               "inherit_properties": True, "analysis_root": str(root)})
        items = items_of(timeline)
        pool = items[1].GetMediaPoolItem() if len(items) > 1 else None
        return {"V1": r.layout(timeline), "the middle is": pool.GetName() if pool else None,
                "the others stay": [uid(items[0]), uid(items[-1])] == [uid(first), uid(last)] if items else False,
                "tracks": int(timeline.GetTrackCount("video") or 0)}

    r.check("edits: the middle clip swapped", swapped,
            {"V1": [[0, 48], [100, 48], [200, 48]], "the middle is": "bare25.mov", "the others stay": True,
             "tracks": tracks}, limit=SLOW)

    sound = r.timeline("Round sound")
    r.put("drop2997", 0, 0, 60)
    picture, = items_of(sound)
    heard = items_of(sound, "audio")
    r.says("timeline", "add_track", {"track_type": "video"})
    r.says("timeline", "add_track", {"track_type": "audio", "audio_type": "stereo"})

    def asked_wrongly() -> Dict[str, Any]:
        """Sound named as a clip of its own: the tool takes picture only, so the answer has to say what it left."""
        answer = r.server.timeline("move_clips", {"clip_ids": [uid(each) for each in heard], "target_track_index": 2,
                                                  "placement": "same_time"})
        rows = answer.get("results") or []
        return {"moved": r.layout(sound, "audio", 2), "the answer says it failed": bool(
            answer.get("error") or answer.get("success") is False or (rows and not any(row.get("success") for row in rows)))}

    r.check("edits: sound alone is refused, and the answer says so", asked_wrongly,
            {"moved": [], "the answer says it failed": True})

    def move(**more: Any) -> Dict[str, Any]:
        r.must_be_ours()
        params = {"clip_ids": [uid(items_of(sound)[0])], "include_linked": True, "target_track_index": 2,
                  "placement": "same_time", **more}
        answer = r.server.timeline("move_clips", params)
        if isinstance(answer, dict) and answer.get("status") == "confirmation_required":
            answer = r.server.timeline("move_clips", {**params, "confirm_token": answer["confirm_token"]})
        return {"V1": r.layout(sound), "A1": r.layout(sound, "audio"),
                "V2": r.layout(sound, track=2), "A2": r.layout(sound, "audio", 2),
                "the answer says it failed": bool(isinstance(answer, dict) and (
                    answer.get("error") or answer.get("success") is False)),
                "errors": [row.get("error") or row.get("warnings") for row in (answer.get("results") or [])
                           for row in [row, *(row.get("linked_results") or [])] if not row.get("success")]}

    length = round(picture.GetDuration())
    # Without target_audio_track_index the sound's copy would go on its own track at the same time.
    r.check("edits: a move whose sound would land on itself changes nothing, and says so", move,
            {"V1": [[0, length]], "A1": [[0, length]], "V2": [], "A2": [], "the answer says it failed": True}, limit=SLOW)
    r.check("edits: picture and sound at 29.97 moved together on 24", lambda: move(target_audio_track_index=2),
            {"V1": [], "A1": [], "V2": [[0, length]], "A2": [[0, length]], "the answer says it failed": False},
            limit=SLOW)


@section
def grade_pages(r: Round) -> None:
    """Which grade calls Resolve takes on which page, and whether the tools say so."""
    timeline = r.timeline("Round grades")
    for offset in (0, 100):
        r.put("film24", offset, media_type=1)
    first, second = items_of(timeline)
    at = {"timeline_item_id": uid(first)}
    cdl = {"NodeIndex": 1, "Slope": [1.1, 1.0, 0.9], "Offset": [0.0, 0.0, 0.0], "Power": [1.0, 1.0, 1.0], "Saturation": 0.9}
    for page in ("color", "edit", "cut", "fairlight", "deliver"):
        r.page(page)
        name = f"Round {page}"
        moved: List[str] = []

        def noting(label: str, do: Callable[[], Any], page: str = page, moved: List[str] = moved) -> Callable[[], Any]:
            def run() -> Any:
                try:
                    return do()
                finally:
                    now = r.resolve.GetCurrentPage()
                    if now != page:
                        moved.append(f"{label} left it on {now}")
                        r.page(page)
            return run

        def version() -> Dict[str, Any]:
            said, _ = r.says("timeline_item_color", "add_version", {**at, "name": name})
            return {"the tool tells the truth": (said == "ok") == (name in (first.GetVersionNameList(0) or [])), "tool": said}

        def load() -> Dict[str, Any]:
            said, _ = r.says("timeline_item_color", "load_version", {**at, "name": "Version 1"})
            there = (first.GetCurrentVersion() or {}).get("versionName") == "Version 1"
            return {"the tool tells the truth": said != "ok" or there, "tool": said}

        def still() -> str:
            r.must_be_ours()
            grabbed = timeline.GrabStill()
            if grabbed:
                album = r.project.GetGallery().GetCurrentStillAlbum()
                return "grabbed" if album.DeleteStills([grabbed]) else "grabbed, and not deleted again"
            return "refused"

        r.check(f"grade_pages: add a version on {page}", noting("add_version", version), {"the tool tells the truth": True})
        r.check(f"grade_pages: load a version on {page}", noting("load_version", load), {"the tool tells the truth": True})
        r.measure(f"grade_pages: set_cdl on {page}", noting("set_cdl", lambda: r.says(
            "timeline_item_color", "set_cdl", {**at, "cdl": cdl})[0]))
        r.measure(f"grade_pages: safe_copy_grade on {page}", noting("safe_copy_grade", lambda: r.says(
            "timeline_item_color", "safe_copy_grade", {**at, "target_ids": [uid(second)]})[0]))
        r.measure(f"grade_pages: reset_all_grades on {page}", noting("reset_all_grades", lambda: r.says(
            "graph", "reset_all_grades", {**at, "source": "item"})[0]))
        r.measure(f"grade_pages: node count on {page}", noting("GetNumNodes", lambda: first.GetNodeGraph().GetNumNodes()))
        # Resolve's own GrabStill opens the Color page (19.1.3.7): a fact to record, put right below by the tool.
        def direct() -> Dict[str, Any]:
            try:
                return {"still": still(), "page afterwards": r.resolve.GetCurrentPage()}
            finally:
                r.page(page)

        r.measure(f"grade_pages: grab a still on {page}", direct)
        r.check(f"grade_pages: nothing left {page} for another page", lambda: list(moved), [])

        def tool_still() -> Dict[str, Any]:
            r.must_be_ours()
            album = r.project.GetGallery().GetCurrentStillAlbum()
            count = len(album.GetStills() or [])
            said, _ = r.says("timeline_ai", "grab_still", {})
            stills = album.GetStills() or []
            if len(stills) > count:  # the disposable project's album: the newest goes again
                album.DeleteStills(stills[count:])
            return {"tool": said, "page": r.resolve.GetCurrentPage()}

        r.check(f"grade_pages: the tool's still grab keeps {page}", tool_still, {"tool": "ok", "page": page})
    r.page("edit")


@section
def imports(r: Round) -> None:
    """Files this server writes, opened by Resolve: EDL, OTIO, FCP XML and, last, DRT."""
    from src.utils import offline_fallback

    if frame_math.parse_frame_rate(r.project.GetSetting("timelineFrameRate")) != 24:
        raise Skip("the files are written at 24 fps and Resolve opens them at the project's rate")
    r.page("edit")
    source = r.timeline("Round source")
    # [offset, length, first source frame]; the gap is there on purpose.
    cuts = [[0, 40, 12], [60, 30, 48]]
    for offset, long, start in cuts:
        r.put("film24", offset, start, start + long, media_type=1)
    folder = r.folder / "imports"
    folder.mkdir()
    origin = frame_math.timecode_to_frames(CLIPS[0].timecode, CLIPS[0].fps)

    def brought_in(path: Path, name: str, **params: Any) -> Dict[str, Any]:
        known = {uid(timeline) for timeline in timelines_of(r.project)}
        answer = r.tool("timeline", "import_timeline_checked", {"path": str(path), "timeline_name": name, **params})
        timeline = next((each for each in timelines_of(r.project) if uid(each) == answer["id"]), None)
        items = items_of(timeline) if timeline else []
        linked = sum(bool(item.GetMediaPoolItem()) for item in items)
        # Every track, as the tool counts: an EDL brings audio too.
        everything = [each for kind in ("video", "audio")
                      for track in range(1, int(timeline.GetTrackCount(kind) or 0) + 1)
                      for each in (timeline.GetItemListInTrack(kind, track) or [])] if timeline else []
        counted = sum(bool(each.GetMediaPoolItem()) for each in everything)
        # The API does not link an imported timeline to clips already in the pool (only the GUI's relink does),
        # so with import_source_clips=False the count is shown, and the tool has to report it as it is.
        said = answer.get("media") or {}
        return {"new": answer["id"] not in known, "layout": r.layout(timeline) if timeline else None,
                "in": [item.GetLeftOffset() for item in items], "linked": linked,
                "the tool says how many are linked": said.get("linked") == counted if timeline else None,
                "the tool warns about offline items": bool(answer.get("warning")) or counted == len(everything)}

    layout = [cut[:2] for cut in cuts]
    honest = {"the tool says how many are linked": True, "the tool warns about offline items": True}
    whole = {"new": True, "layout": layout, "in": [cut[2] for cut in cuts], **honest}

    def authored(target: str) -> Dict[str, Any]:
        if not offline_fallback.capabilities()["available"]:
            raise Skip("node or the authoring module is missing, so no file could be written")
        plan = [{"path": str(r.paths["film24"]), "record_frame": offset, "media_start_tc_frame": origin,
                 "start_frame": start + (origin if target == "edl" else 0), "duration_frames": long}
                for offset, long, start in cuts]
        path = folder / f"written.{target}"
        offline_fallback.author(plan, str(path), target=target, name=f"Round {target}", fps=24)
        return brought_in(path, f"Round {target}", import_source_clips=False)

    # An EDL names its source by a reel of eight letters, so whether it links is only shown.
    r.check("imports: an EDL we wrote", lambda: authored("edl"), {"new": True, "layout": layout, **honest}, limit=SLOW)
    r.check("imports: an OTIO we wrote", lambda: authored("otio"), whole, limit=SLOW)

    def sent_out(kind: str, path: Path) -> Path:
        if uid(r.project.GetCurrentTimeline()) != uid(source):
            r.tool("timeline", "set_current", {"id": uid(source)})
        return Path(r.tool("timeline", "export_timeline_checked", {"path": str(path), "format": kind})["primary_file"])

    r.check("imports: an FCP XML we rewrote", lambda: brought_in(
        sent_out("fcp7xml", folder / "cut.xml"), "Round xml", sanitize_media=True, import_source_clips=False),
        whole, limit=SLOW)

    def native() -> Dict[str, Any]:
        path = sent_out("drt", folder / "cut.drt")
        # Resolve takes the name from the file and answers with a timeline that already has it.
        r.tool("timeline", "set_name", {"name": "Round source, renamed"})
        known = {uid(timeline) for timeline in timelines_of(r.project)}
        answer = r.tool("timeline", "import_timeline_checked", {"path": str(path)})
        timeline = next((each for each in timelines_of(r.project) if uid(each) == answer["id"]), None)
        items = items_of(timeline) if timeline else []
        return {"new": answer["id"] not in known, "layout": r.layout(timeline) if timeline else None,
                "in": [item.GetLeftOffset() for item in items],
                "linked": sum(bool(item.GetMediaPoolItem()) for item in items)}

    # Last: a DRT that Resolve refuses opens a dialog, and the call waits until a person closes it.
    r.check("imports: a DRT back into its project", native,
            {"new": True, "layout": layout, "in": [cut[2] for cut in cuts], "linked": len(cuts)}, limit=SLOW)


@section
def roundtrip(r: Round) -> None:
    """A graded timeline sent out and brought back: what of the grade survives, per format.

    The grade is read as the 33-point LUT Resolve exports for an item, so two items with
    the same file have the same look. The original timeline must be untouched at the end.
    """
    import hashlib

    timeline = r.timeline("Round graded")
    for offset in (0, 100):
        r.put("film24", offset, media_type=1)
    placed = items_of(timeline)
    if len(placed) != 2:
        now = r.project.GetCurrentTimeline()
        raise AssertionError(f"{len(placed)} items on the new timeline; the current one is "
                             f"{now.GetName() if now else None!r} with {len(items_of(now)) if now else 0}")
    first, second = placed
    r.page("color")
    folder = r.folder / "roundtrip"
    folder.mkdir()
    counter = [0]

    headers: List[str] = []

    def look_of(item: Any) -> Optional[str]:
        """A hash of the LUT's numbers only: its title and comments name the clip and timeline."""
        r.must_be_ours()
        counter[0] += 1
        path = folder / f"look-{counter[0]}.cube"
        said = item.ExportLUT(r.resolve.EXPORT_LUT_33PTCUBE, str(path))
        if not said or not path.exists():
            return f"no LUT: ExportLUT said {said!r} on {r.resolve.GetCurrentPage()}"
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        headers.extend(line for line in lines[:6] if line[:1].isalpha() or line.startswith("#"))
        rows = [line for line in lines if line[:1].isdigit() or line[:1] in "-."]
        return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]

    def print_of(item: Any) -> Dict[str, Any]:
        return {"look": look_of(item), "nodes": item.GetNodeGraph().GetNumNodes(),
                "versions": sorted(item.GetVersionNameList(0) or []),
                "current": (item.GetCurrentVersion() or {}).get("versionName")}

    plain = look_of(first)
    cdl = {"NodeIndex": "1", "Slope": "1.2 1.0 0.8", "Offset": "0.02 0.0 -0.02", "Power": "1.0 1.0 1.0", "Saturation": "0.7"}
    r.check("roundtrip: a CDL is set", lambda: bool(first.SetCDL(cdl)), True)
    r.check("roundtrip: a second version on the other clip", lambda: bool(second.AddVersion("Round B", 0)), True)
    r.check("roundtrip: its grade is set", lambda: bool(second.SetCDL({**cdl, "Slope": "0.8 1.0 1.2"})), True)
    original = [print_of(first), print_of(second)]
    r.check("roundtrip: the LUT read tells a graded clip from a plain one",
            lambda: bool(plain and not plain.startswith("no LUT") and plain != original[0]["look"]
                         and original[0]["look"] != original[1]["look"]), True)
    layout = r.layout(timeline)

    def back(kind: str, suffix: str) -> Dict[str, Any]:
        r.must_be_ours()
        if uid(r.project.GetCurrentTimeline()) != uid(timeline):
            r.tool("timeline", "set_current", {"id": uid(timeline)})
        path = Path(r.tool("timeline", "export_timeline_checked",
                           {"path": str(folder / f"graded{suffix}"), "format": kind})["primary_file"])
        known = {uid(each) for each in timelines_of(r.project)}
        answer = r.tool("timeline", "import_timeline_checked",
                        {"path": str(path), "timeline_name": f"Round back {kind}", "import_source_clips": False})
        if answer["id"] in known:
            raise AssertionError(f"the {kind} import answered with a timeline that was already there")
        copy = next(each for each in timelines_of(r.project) if uid(each) == answer["id"])
        r.tool("timeline", "set_current", {"id": answer["id"]})
        r.page("color")
        items = items_of(copy)
        prints = [print_of(item) for item in items]
        return {"layout kept": r.layout(copy) == layout,
                "look kept": [p["look"] == o["look"] for p, o in zip(prints, original)],
                "looks like plain": [p["look"] == plain for p in prints],
                "versions": [p["versions"] for p in prints], "nodes": [p["nodes"] for p in prints]}

    for kind, suffix in (("drt", ".drt"), ("fcpxml", ".fcpxml"), ("fcp7xml", ".xml"), ("aaf", ".aaf")):
        r.measure(f"roundtrip: {kind} keeps the grade", lambda kind=kind, suffix=suffix: back(kind, suffix))
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.page("color")
    r.check("roundtrip: the original is untouched", lambda: [print_of(item) for item in items_of(timeline)], original)
    r.measure("roundtrip: what a LUT file says besides its numbers", lambda: sorted(set(headers))[:12])
    r.page("edit")


@section
def viewer(r: Round) -> None:
    """open_in_viewer brings the one running Resolve forward by process id and sends Go to In."""
    from src.utils import resolve_runtime

    if sys.platform != "darwin":
        raise Skip("bringing Resolve forward by its process id is macOS only")
    pids = resolve_runtime.running_pids() or set()
    if len(pids) != 1:
        raise Skip(f"{len(pids)} Resolve processes are running; the tool sends nothing then")
    answer = r.check("viewer: open a clip with a mark", lambda: r.tool("media_pool_item", "open_in_viewer", {
        "clip_id": r.clip_id("film24"), "page": "media", "mark_in_seconds": 0.5, "mark_out_seconds": 1.5}),
        "any answer", same=lambda expected, got: isinstance(got, dict))
    answer = answer or {}
    r.check("viewer: Resolve was brought forward by its process id",
            lambda: {k: (answer.get("focus") or {}).get(k) for k in ("activated", "pid")},
            {"activated": True, "pid": next(iter(pids))})
    r.measure("viewer: the Go to In key", lambda: answer.get("playhead_jump"))
    r.measure("viewer: marks read back", lambda: _ser_marks(r.clips["film24"].GetMarkInOut()))
    r.tool("media_pool_item", "clear_mark_in_out", {"clip_id": r.clip_id("film24")})
    r.page("edit")


@section
def drt_slip(r: Round) -> None:
    """Measurement: a slip written into an exported DRT, by its <In> frames only, imported back."""
    import re

    timeline = r.timeline("Round drt slip")
    r.put("film24", 0, 12, 60, media_type=1)
    r.put("film24", 100, 30, 78, media_type=1)
    first = items_of(timeline)[0]
    r.page("color")
    first.SetCDL({"NodeIndex": "1", "Slope": "1.2 1.0 0.8", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "0.7"})
    folder = r.folder / "drt_slip"
    folder.mkdir()
    source = Path(r.tool("timeline", "export_timeline_checked",
                         {"path": str(folder / "out.drt"), "format": "drt"})["primary_file"])

    def ins() -> List[str]:
        with zipfile.ZipFile(source) as archive:
            found = [value for name in archive.namelist() if name.startswith("SeqContainer/")
                     for value in re.findall(r"<In>([^<]*)</In>", archive.read(name).decode())]
        if not found:
            raise Skip("the exported file has no <In> to rewrite")
        return found

    found = r.measure("drt_slip: the <In> values of a 12 and a 30 frame in-point", ins)
    edited = folder / "slipped.drt"

    def write() -> int:
        changed = 0
        with zipfile.ZipFile(source) as archive, zipfile.ZipFile(edited, "w", zipfile.ZIP_DEFLATED) as out:
            for name in archive.namelist():
                data = archive.read(name)
                if name.startswith("SeqContainer/"):
                    text, n = re.subn(r"<In>12(\|[^<]*)?</In>", lambda m: f"<In>20{m.group(1) or ''}</In>",
                                      data.decode(), count=1)
                    changed += n
                    data = text.encode()
                out.writestr(archive.getinfo(name), data)
        return changed

    if not found or r.check("drt_slip: one <In> of 12 rewritten to 20", write, 1) != 1:
        return
    known = {uid(each) for each in timelines_of(r.project)}

    def back() -> Dict[str, Any]:
        r.must_be_ours()
        made = r.project.GetMediaPool().ImportTimelineFromFile(str(edited), {"importSourceClips": False})
        if not made:
            return {"imported": False}
        new = uid(made) not in known
        r.tool("timeline", "set_current", {"id": uid(made)})
        r.page("color")
        items = items_of(made)
        return {"new timeline": new, "name": made.GetName(), "layout": r.layout(made),
                "in": [item.GetLeftOffset() for item in items],
                "nodes": [item.GetNodeGraph().GetNumNodes() for item in items]}

    r.measure("drt_slip: imported back", back)
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.measure("drt_slip: the original's in-points", lambda: [item.GetLeftOffset() for item in items_of(timeline)])
    r.page("edit")


def _drt_variant(source: Path, target: Path, start: int, change: Callable[[str], str]) -> int:
    """Write ``target``: ``source`` with ``change`` applied to every clip element at record frame ``start``."""
    import re

    changed = 0

    def each(match: Any) -> str:
        nonlocal changed
        if re.search(r"<Start>([^<]*)</Start>", match.group(0)).group(1) != str(start):
            return match.group(0)
        changed += 1
        return change(match.group(0))

    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
        for name in archive.namelist():
            data = archive.read(name)
            if name.startswith("SeqContainer/"):
                data = re.sub(r'<(Sm2TiVideoClip|Sm2TiAudioClip) DbId="[^"]+">[\s\S]*?</\1>', each,
                              data.decode("utf-8")).encode("utf-8")
            out.writestr(archive.getinfo(name), data)
    return changed


def _drt_moved(element: str, frames: int, keep: Optional[int] = None) -> str:
    """The clip ``frames`` later in record and source, ``keep`` frames long (default: what is left)."""
    import re

    def number(tag: str) -> int:
        value = re.search(rf"<{tag}>([^<]*)</{tag}>", element)
        if value is None:
            return 0
        if not re.fullmatch(r"-?\d+", value.group(1)):
            raise Skip(f"<{tag}> is {value.group(1)!r}, not a plain frame count")
        return int(value.group(1))

    start, length = number("Start"), number("Duration")
    source_in = 0 if "<In/>" in element else number("In")
    out = re.sub(r"<Start>[^<]*</Start>", f"<Start>{start + frames}</Start>", element, count=1)
    out = re.sub(r"<Duration>[^<]*</Duration>", f"<Duration>{keep if keep is not None else length - frames}</Duration>",
                 out, count=1)
    return (out.replace("<In/>", f"<In>{source_in + frames}</In>", 1) if "<In/>" in out
            else re.sub(r"<In>[^<]*</In>", f"<In>{source_in + frames}</In>", out, count=1))


def _drt_fresh_ids(element: str) -> str:
    import re
    import uuid

    for old in set(re.findall(r'DbId="([^"]+)"', element)):
        element = element.replace(old, str(uuid.uuid4()))  # and every reference to it, such as pActive
    return element


@section
def drt_split(r: Round) -> None:
    """Measurement: a head trim and a split written into an exported DRT (linked sound, a grade), imported back."""
    import re
    import shutil

    timeline = r.timeline("Round drt split")
    r.put("film24", 0, 12, 60)  # video and its linked audio
    r.put("film24", 100, 0, 48, media_type=1)
    first = items_of(timeline)[0]
    r.page("color")
    first.SetCDL({"NodeIndex": "1", "Slope": "1.2 1.0 0.8", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "0.7"})
    r.page("edit")
    folder = r.folder / "drt_split"
    folder.mkdir()
    source = Path(r.tool("timeline", "export_timeline_checked",
                         {"path": str(folder / "out.drt"), "format": "drt"})["primary_file"])
    keep = REPO / "logs" / "live-runs" / f"drt-split-{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    keep.mkdir(parents=True, exist_ok=True)
    origin = timeline.GetStartFrame()

    def linked(item: Any) -> Any:
        try:
            return sorted(f"{other.GetName()}@{other.GetStart() - origin}" for other in (item.GetLinkedItems() or []))
        except Exception as exc:  # noqa: BLE001 - a measurement: say what came back
            return f"{type(exc).__name__}: {exc}"

    r.measure("drt_split: the original's linked items", lambda: linked(first))
    counter = [0]

    def look_of(item: Any) -> Optional[str]:
        import hashlib

        counter[0] += 1
        path = folder / f"look-{counter[0]}.cube"
        said = item.ExportLUT(r.resolve.EXPORT_LUT_33PTCUBE, str(path))
        if not said or not path.exists():
            return None
        rows = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line[:1].isdigit() or line[:1] in "-."]
        return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]

    r.page("color")
    r.measure("drt_split: the original's looks", lambda: [look_of(item) for item in items_of(timeline)])
    r.page("edit")

    def in_where() -> Dict[str, Any]:
        with zipfile.ZipFile(source) as archive:
            names = archive.namelist()
            clip_id = first.GetUniqueId()
            return {"entries": names,
                    "item id in": [name for name in names if clip_id in archive.read(name).decode("utf-8", "replace")],
                    "ins": [value for name in names if name.startswith("SeqContainer/")
                            for value in re.findall(r"<In>([^<]*)</In>", archive.read(name).decode("utf-8"))]}

    r.measure("drt_split: what the file holds", in_where)

    def split(element: str) -> str:
        return (_drt_moved(element, 0, keep=20) + "\n</Element>\n<Element>\n"
                + _drt_fresh_ids(_drt_moved(element, 20)))

    variants = {"head trim 6": lambda element: _drt_moved(element, 6), "split at 20": split}
    for label, change in variants.items():
        target = folder / f"{label.replace(' ', '-')}.drt"
        try:
            count = _drt_variant(source, target, origin, change)
        except Skip as exc:
            r.results.add(f"drt_split: {label}", "a file", None, SKIPPED, str(exc), 0)
            continue
        shutil.copy2(target, keep / target.name)
        known = {uid(each) for each in timelines_of(r.project)}

        def back(target: Path = target, count: int = count) -> Dict[str, Any]:
            r.must_be_ours()
            made = r.project.GetMediaPool().ImportTimelineFromFile(str(target), {"importSourceClips": False})
            if not made:
                return {"clips changed": count, "imported": False}
            r.tool("timeline", "set_current", {"id": uid(made)})
            start = made.GetStartFrame()
            out = {"clips changed": count, "new timeline": uid(made) not in known}
            for kind in ("video", "audio"):
                out[kind] = [[item.GetStart() - start, item.GetDuration(), item.GetLeftOffset()]
                             for item in items_of(made, kind)]
            r.page("color")
            out["nodes"] = [item.GetNodeGraph().GetNumNodes() for item in items_of(made)]
            out["looks"] = [look_of(item) for item in items_of(made)]
            r.page("edit")
            out["linked"] = [linked(item) for item in items_of(made)]
            out["ids distinct"] = len({uid(item) for item in items_of(made)}) == len(items_of(made))
            return out

        r.measure(f"drt_split: {label}, imported back", back)
    shutil.copy2(source, keep / "original.drt")
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.measure("drt_split: the original afterwards",
              lambda: [[item.GetStart() - origin, item.GetDuration(), item.GetLeftOffset()] for item in items_of(timeline)])
    r.measure("drt_split: the files are kept in", lambda: str(keep))


@section
def undo_probe(r: Round) -> None:
    """Measurement: does Cmd+Z in Resolve take back an edit made through the scripting API?"""
    if sys.platform != "darwin":
        raise Skip("keys are sent by process id on macOS only")
    from src.utils import resolve_focus

    timeline = r.timeline("Round undo probe")
    r.put("film24", 0, 0, 48, media_type=1)
    r.page("edit")

    def undo() -> Dict[str, Any]:
        r.must_be_ours()
        said = resolve_focus.activate()
        time.sleep(0.6)
        pid, _ = resolve_focus.target_pid()
        proc = subprocess.run(["osascript", "-e", resolve_focus.key_script(pid, 6, "command down")],
                              capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
        time.sleep(1.0)
        return {"activated": said.get("activated"), "key": (proc.stdout or proc.stderr).strip()}

    def menu() -> Any:
        pid, why = resolve_focus.target_pid()
        if pid is None:
            return why
        script = ('tell application "System Events"\n'
                  f'  set p to first process whose unix id is {pid}\n'
                  '  return name of every menu item of menu 1 of menu bar item "Edit" of menu bar 1 of p\n'
                  'end tell')
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL)
        return (proc.stdout or proc.stderr).strip()[:300]

    item = items_of(timeline)[0]
    r.measure("undo_probe: the Edit menu before", menu)
    item.SetClipColor("Orange")
    r.measure("undo_probe: the Edit menu after an API clip colour", menu)
    r.measure("undo_probe: clip colour set through the API", item.GetClipColor)
    r.measure("undo_probe: Cmd+Z sent", undo)
    r.measure("undo_probe: clip colour after Cmd+Z", lambda: items_of(timeline)[0].GetClipColor())
    r.put("film24", 100, 0, 24, media_type=1)
    r.measure("undo_probe: items after an API append", lambda: len(items_of(timeline)))
    r.measure("undo_probe: the Edit menu after an API append", menu)
    r.measure("undo_probe: Cmd+Z sent again", undo)
    r.measure("undo_probe: items after Cmd+Z", lambda: len(items_of(timeline)))
    r.measure("undo_probe: clip colour after the second Cmd+Z", lambda: items_of(timeline)[0].GetClipColor())


@section
def edit_undo(r: Round) -> None:
    """resolve_control undo_last_edit takes back the caller's own last edit, and only that:
    two steps since the reading, a wrong name and a step that moved before the click are refused."""
    if sys.platform != "darwin":
        raise Skip("Edit > History is read through System Events: macOS only")
    from src.utils import resolve_edit_history

    timeline = r.timeline("Round edit undo")
    r.put("film24", 0, 0, 48, media_type=1)
    r.page("edit")
    colour = lambda: items_of(timeline)[0].GetClipColor()

    def since() -> List[str]:
        return r.tool("resolve_control", "get_edit_history", {})["done"]

    before = since()
    items_of(timeline)[0].SetClipColor("Orange")
    r.check("edit_undo: a wrong expected name is refused and nothing changes",
            lambda: [r.says("resolve_control", "undo_last_edit", {"since": before, "expect": "Ripple Delete"})[0],
                     colour()],
            ["UNDO_NOT_OURS", "Orange"])
    r.check("edit_undo: the API clip colour is undone",
            lambda: {k: v for k, v in r.tool("resolve_control", "undo_last_edit",
                                             {"since": before, "expect": "Change Clip Color"}).items()
                     if k in ("undone", "verified", "step")},
            {"undone": True, "verified": True, "step": "Change Clip Color"})
    r.check("edit_undo: the clip colour afterwards", colour, "")

    before = since()
    items_of(timeline)[0].SetClipColor("Orange")
    r.put("film24", 100, 0, 24, media_type=1)
    r.check("edit_undo: two steps since the reading are refused, nothing changes",
            lambda: [r.says("resolve_control", "undo_last_edit", {"since": before})[0],
                     colour(), len(items_of(timeline))],
            ["UNDO_NOT_OURS", "Orange", 2])

    def moved() -> Any:
        # The check inside the click script: told a different current step, it must not click.
        pid, _ = resolve_focus_pid()
        proc = resolve_edit_history._osascript(resolve_edit_history._UNDO, str(pid), "Not the current step")
        return [(proc.stdout or proc.stderr).strip().split("\t")[0], len(items_of(timeline)), colour()]

    def resolve_focus_pid():
        from src.utils import resolve_focus
        return resolve_focus.target_pid()

    r.check("edit_undo: the click script does not click when the current step is not the one named",
            moved, ["moved", 2, "Orange"])
    before = since()
    r.put("film24", 200, 0, 24, media_type=1)
    r.check("edit_undo: an API append is undone without naming it",
            lambda: [r.tool("resolve_control", "undo_last_edit", {"since": before}).get("verified"),
                     len(items_of(timeline)), colour()],
            [True, 2, "Orange"])


@section
def copy_edit(r: Round) -> None:
    """Slip and tail trim through an edited DRT copy (timeline edit_as_copy): the copy has the
    edit and the grade, linked audio follows, and the original is untouched and kept."""
    import hashlib

    timeline = r.timeline("Round copy edit")
    r.put("film24", 0, 12, 60)  # video and its linked audio
    r.put("film24", 100, 0, 48, media_type=1)  # in-point at the first frame: the file writes <In/>
    placed = items_of(timeline)
    if len(placed) != 2:
        raise AssertionError(f"{len(placed)} video items on the new timeline")
    first, second = placed
    folder = r.folder / "copy_edit"
    folder.mkdir()
    counter = [0]

    def look_of(item: Any) -> Optional[str]:
        r.must_be_ours()
        counter[0] += 1
        path = folder / f"look-{counter[0]}.cube"
        said = item.ExportLUT(r.resolve.EXPORT_LUT_33PTCUBE, str(path))
        if not said or not path.exists():
            return f"no LUT: ExportLUT said {said!r} on {r.resolve.GetCurrentPage()}"
        rows = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line[:1].isdigit() or line[:1] in "-."]
        return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]

    def state(tl: Any) -> Dict[str, Any]:
        return {kind: [[item.GetStart() - tl.GetStartFrame(), item.GetDuration(), item.GetLeftOffset()]
                       for item in items_of(tl, kind)] for kind in ("video", "audio")}

    r.page("color")
    first.SetCDL({"NodeIndex": "1", "Slope": "1.2 1.0 0.8", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "0.7"})
    look = r.measure("copy_edit: the graded clip's look", lambda: look_of(first))
    r.page("edit")
    before = r.measure("copy_edit: the original, [start, length, in] per item", lambda: state(timeline))
    count = len(timelines_of(r.project))

    def refused() -> Dict[str, Any]:
        try:
            r.tool("timeline", "edit_as_copy", {"edits": [{"timeline_item_id": uid(first), "slip_frames": 500}]})
            return {"refused": None, "timelines added": len(timelines_of(r.project)) - count}
        except ToolError as exc:
            return {"refused": exc.code, "timelines added": len(timelines_of(r.project)) - count}

    r.check("copy_edit: a slip past the media is refused and adds nothing", refused,
            {"refused": "SLIP_OUT_OF_MEDIA", "timelines added": 0})

    def edit() -> Dict[str, Any]:
        try:
            answer = r.tool("timeline", "edit_as_copy", {
                "edits": [{"timeline_item_id": uid(first), "slip_frames": 8, "trim_tail_frames": 10},
                          {"timeline_item_id": uid(second), "slip_frames": 6}],
                "revision_name": "Round copy edit v2"})
        except ToolError as exc:
            return {"error": exc.code, "message": exc.args[-1] if exc.args else None}
        copy = r.project.GetCurrentTimeline()
        return {"status": answer["operation"]["status"], "current": copy.GetName(), "is the original": uid(copy) == uid(timeline),
                "timelines added": len(timelines_of(r.project)) - count, "state": state(copy)}

    audio_after = [[start, length - 10, source_in + 8] for start, length, source_in in before["audio"]]
    got = r.check("copy_edit: slip 8 + trim 10 and a slip 6 from the first frame, as a new current timeline", edit, {
        "status": "done", "current": "Round copy edit v2", "is the original": False, "timelines added": 1,
        "state": {"video": [[0, 38, 20], [100, 48, 6]], "audio": audio_after}})
    if not got or got.get("error"):
        r.measure("copy_edit: what refused it", lambda: got)
        r.check("copy_edit: the original after a refused edit", lambda: state(timeline), before)
        return
    copy = r.project.GetCurrentTimeline()
    r.page("color")
    r.check("copy_edit: the copy's graded clip has the original's look", lambda: look_of(items_of(copy)[0]), look)
    r.page("edit")
    r.check("copy_edit: the original is untouched", lambda: state(timeline), before)
    r.tool("timeline", "set_current", {"id": uid(timeline)})

    def to_playhead() -> Dict[str, Any]:
        fps = frame_math.parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
        drop = bool(frame_math.timeline_drop_frame(timeline, fps))
        mark = frame_math.frames_to_timecode(timeline.GetStartFrame() + 5, fps, drop_frame=drop)
        if not timeline.SetCurrentTimecode(mark):
            raise Skip(f"the playhead could not be put at {mark}")
        try:
            r.tool("timeline", "edit_as_copy", {"edits": [{"timeline_item_id": uid(first), "trim_to_playhead": "head"}],
                                                "revision_name": "Round copy edit head"})
        except ToolError as exc:
            return {"error": exc.code}
        return {"current": r.project.GetCurrentTimeline().GetName(), "state": state(r.project.GetCurrentTimeline())}

    audio_head = [[start + 5, length - 5, source_in + 5] if start == 0 else [start, length, source_in]
                  for start, length, source_in in before["audio"]]
    head_wanted = {"current": "Round copy edit head", "state": {"video": [[5, 43, 17], [100, 48, 0]], "audio": audio_head}}
    if r.check("copy_edit: trim the head to the playhead, 5 frames in", to_playhead, head_wanted) == head_wanted:
        r.page("color")
        r.check("copy_edit: the head-trimmed copy keeps the look",
                lambda: look_of(items_of(r.project.GetCurrentTimeline())[0]), look)
        r.page("edit")
        r.check("copy_edit: the original is still untouched", lambda: state(timeline), before)
        r.tool("timeline", "set_current", {"id": uid(timeline)})

    def split_here() -> Dict[str, Any]:
        fps = frame_math.parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
        drop = bool(frame_math.timeline_drop_frame(timeline, fps))
        mark = frame_math.frames_to_timecode(timeline.GetStartFrame() + 20, fps, drop_frame=drop)
        if not timeline.SetCurrentTimecode(mark):
            raise Skip(f"the playhead could not be put at {mark}")
        try:
            r.tool("timeline", "edit_as_copy", {"edits": [{"timeline_item_id": uid(first), "split_at_playhead": True}],
                                                "revision_name": "Round copy edit split"})
        except ToolError as exc:
            return {"error": exc.code, "message": exc.args[-1] if exc.args else None}
        copy = r.project.GetCurrentTimeline()
        origin = copy.GetStartFrame()
        return {"current": copy.GetName(), "state": state(copy),
                "links": [sorted(other.GetStart() - origin for other in (item.GetLinkedItems() or []))
                          for item in items_of(copy)]}

    audio_split = []
    for start, length, source_in in before["audio"]:
        audio_split += ([[start, 20, source_in], [start + 20, length - 20, source_in + 20]] if start == 0
                        else [[start, length, source_in]])
    split_wanted = {"current": "Round copy edit split",
                    "state": {"video": [[0, 20, 12], [20, 28, 32], [100, 48, 0]], "audio": audio_split},
                    "links": [[0], [20], []]}
    if r.check("copy_edit: split at the playhead, 20 frames in, each piece linked to its own sound", split_here,
               split_wanted) == split_wanted:
        r.page("color")
        r.check("copy_edit: both pieces keep the look",
                lambda: [look_of(item) for item in items_of(r.project.GetCurrentTimeline())[:2]], [look, look])
        r.page("edit")
        r.check("copy_edit: the original is untouched after the split", lambda: state(timeline), before)
        r.tool("timeline", "set_current", {"id": uid(timeline)})


def mean_luma(path: Path) -> float:
    """The average brightness (0 to 255) of a still, read with ffmpeg."""
    done = run_tree(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vf", "scale=160:-1",
                     "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], timeout=60, check=True, capture_output=True)
    return sum(done.stdout) / len(done.stdout)


@section
def copy_transition(r: Round) -> None:
    """A cross dissolve added through timeline edit_as_copy: it reads back at the planned span, it is
    drawn (stills, not only the item list), the grade stays, and the original is untouched."""
    timeline = r.timeline("Round copy transition")
    r.put("film24", 0, 12, 60, media_type=1)
    r.put("film24", 48, 40, 88, media_type=1)  # touches the first; both have frames past the cut
    r.put("film24", 96, 0, 30, media_type=1)  # starts at its first frame: nothing before the cut
    if len(items_of(timeline)) != 3:
        raise AssertionError(f"{len(items_of(timeline))} video items on the new timeline")
    first, second, _ = items_of(timeline)
    folder = r.folder / "copy_transition"
    folder.mkdir()

    def state(tl: Any) -> List[List[Any]]:
        """[name when it has no media, start, length, in-point when it has media] per video item."""
        origin = tl.GetStartFrame()
        return [[None if item.GetMediaPoolItem() else item.GetName(), item.GetStart() - origin, item.GetDuration(),
                 item.GetLeftOffset() if item.GetMediaPoolItem() else None] for item in items_of(tl)]

    def picture(tl: Any, offset: int) -> float:
        r.must_be_ours()
        fps = frame_math.parse_frame_rate(tl.GetSetting("timelineFrameRate"))
        drop = bool(frame_math.timeline_drop_frame(tl, fps))
        mark = frame_math.frames_to_timecode(tl.GetStartFrame() + offset, fps, drop_frame=drop)
        tl.SetCurrentTimecode(mark)
        time.sleep(0.5)
        if tl.GetCurrentTimecode() != mark:
            raise Skip(f"the playhead could not be put at {mark}")
        path = folder / f"{uid(tl)}-{offset}.png"
        r.tool("project_settings", "export_frame_as_still", {"path": str(path)})
        return round(mean_luma(path), 2)

    r.page("color")
    first.SetCDL({"NodeIndex": "1", "Slope": "0.35 0.35 0.35", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    r.page("edit")
    before = r.measure("copy_transition: the original, [start, length, in] per item", lambda: state(timeline))
    frames = (30, 42, 48, 54, 66)
    plain = r.measure("copy_transition: the original's brightness around the cut",
                      lambda: {str(at): picture(timeline, at) for at in frames})

    def refused(item: Any, length: int) -> str:
        return r.says("timeline", "edit_as_copy",
                      {"edits": [{"timeline_item_id": uid(item), "transition_frames": length}]})[0]

    count = len(timelines_of(r.project))
    r.check("copy_transition: refused where the next clip has no frames before the cut, and nothing is added",
            lambda: [refused(second, 12), len(timelines_of(r.project)) - count], ["NOT_ENOUGH_HANDLE", 0])

    def dissolve() -> Dict[str, Any]:
        try:
            answer = r.tool("timeline", "edit_as_copy", {
                "edits": [{"timeline_item_id": uid(first), "transition_frames": 24}],
                "revision_name": "Round copy transition v2"})
        except ToolError as exc:
            return {"error": exc.code, "message": exc.args[-1] if exc.args else None}
        copy = r.project.GetCurrentTimeline()
        return {"status": answer["operation"]["status"], "current": copy.GetName(),
                "items": sorted(state(copy), key=lambda row: (row[1], row[2]))}

    wanted = {"status": "done", "current": "Round copy transition v2",
              "items": sorted([*before, ["Cross Dissolve", 36, 24, None]], key=lambda row: (row[1], row[2]))}
    if r.check("copy_transition: a 24-frame dissolve centred on the cut, every clip as it was", dissolve, wanted) != wanted:
        return
    copy = r.project.GetCurrentTimeline()
    drawn = r.measure("copy_transition: the copy's brightness around the cut",
                      lambda: {str(at): picture(copy, at) for at in frames})
    r.check("copy_transition: outside the dissolve the picture is the original's",
            lambda: [abs(drawn[at] - plain[at]) < 1.0 for at in ("30", "66")], [True, True])
    r.check("copy_transition: inside it the first clip fades evenly into the second (0.25, 0.5, 0.75)",
            lambda: [round((drawn[at] - plain["30"]) / (plain["66"] - plain["30"]), 2) for at in ("42", "48", "54")],
            [0.25, 0.5, 0.75], same=lambda expected, got: all(abs(a - b) <= 0.12 for a, b in zip(expected, got)))
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.check("copy_transition: the original is untouched", lambda: state(timeline), before)


def small_frames(path: Path) -> List[bytes]:
    """Every picture in a file as 96x54 gray, by ffmpeg."""
    done = run_tree(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vf", "scale=96:54,format=gray",
                     "-f", "rawvideo", "-"], timeout=120, check=True, capture_output=True)
    data, size = done.stdout, 96 * 54
    return [data[at:at + size] for at in range(0, len(data) - size + 1, size)]


def nearest_frame(picture: bytes, frames: Sequence[bytes]) -> int:
    """Which of ``frames`` the picture shows: the least absolute difference."""
    return min(range(len(frames)), key=lambda n: sum(abs(a - b) for a, b in zip(picture, frames[n])))


def shown_frame(r: Round, timeline: Any, offset: int, folder: Path, frames: Sequence[bytes]) -> int:
    """The source frame drawn ``offset`` frames into the timeline, from an exported still."""
    r.must_be_ours()
    fps = frame_math.parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
    drop = bool(frame_math.timeline_drop_frame(timeline, fps))
    mark = frame_math.frames_to_timecode(timeline.GetStartFrame() + offset, fps, drop_frame=drop)
    timeline.SetCurrentTimecode(mark)
    time.sleep(0.5)
    if timeline.GetCurrentTimecode() != mark:
        raise Skip(f"the playhead could not be put at {mark}")
    path = folder / f"{uid(timeline)}-{offset}.png"
    r.tool("project_settings", "export_frame_as_still", {"path": str(path)})
    return nearest_frame(small_frames(path)[0], frames)


@section
def copy_speed(r: Round) -> None:
    """Clip speeds through timeline edit_as_copy: each clip shows the planned source frames (stills, not only
    the item list), keeps its place and grade, and the original is untouched."""
    timeline = r.timeline("Round copy speed")
    # source in-point, the edit, [length, in-point] after it; an in-point the speed does not divide is a fraction
    rows = [(12, {"speed_percent": 200}, [24, 6]), (13, {"speed_percent": 200}, [24, 6]),
            (40, {"speed_percent": 50}, [24, 80]), (10, {"speed_percent": 75}, [24, 13]),
            (10, {"speed_percent": 110, "speed_keeps": "frames"}, [22, 9]),
            (12, {"speed_percent": -100}, [24, 60]), (13, {"speed_percent": -50}, [24, 141]),
            (40, {"speed_percent": 0}, [24, 0]),
            (12, {"speed_ramp": [{"frames": 12, "percent": 50}, {"frames": 14, "percent": 200}]}, [26, 0])]

    def planned(source_in: int, edit: Dict[str, Any], length: int, at: int) -> int:
        """The source frame that should show ``at`` frames into the clip."""
        if "speed_ramp" in edit:
            first, second = edit["speed_ramp"]
            slow = min(at, first["frames"])
            return int(source_in + (slow * first["percent"] + (at - slow) * second["percent"]) / 100)
        speed = edit["speed_percent"]
        return int(source_in + (at if speed >= 0 else length - 1 - at) * abs(speed) / 100 + 1e-6)

    for place, (source_in, *_) in enumerate(rows):
        r.put("film24", place * 30, source_in, source_in + 24, media_type=1)
    r.put("film24", 280, 12, 60)  # left alone
    placed = items_of(timeline)
    if len(placed) != len(rows) + 1:
        raise AssertionError(f"{len(placed)} video items on the new timeline")
    folder = r.folder / "copy_speed"
    folder.mkdir()
    frames = small_frames(r.paths["film24"])

    def state(tl: Any) -> List[List[int]]:
        return [[item.GetStart() - tl.GetStartFrame(), item.GetDuration(), item.GetLeftOffset()] for item in items_of(tl)]

    def refused(item: Any, **row: Any) -> str:
        return r.says("timeline", "edit_as_copy", {"edits": [{"timeline_item_id": uid(item), **row}]})[0]

    r.page("color")
    placed[0].SetCDL({"NodeIndex": "1", "Slope": "0.8 0.8 0.8", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    r.page("edit")
    before = r.measure("copy_speed: the original, [start, length, in] per item", lambda: state(timeline))
    r.check("copy_speed: control, the source frames shown at 100%",
            lambda: [shown_frame(r, timeline, at, folder, frames) for at in (0, 23, 30, 53)], [12, 35, 13, 36])
    count = len(timelines_of(r.project))
    r.check("copy_speed: refused with too little media or no room; nothing is added",
            lambda: [refused(placed[0], speed_percent=500), refused(placed[0], speed_percent=50, speed_keeps="frames"),
                     len(timelines_of(r.project)) - count],
            ["NOT_ENOUGH_HANDLE", "NO_ROOM", 0])

    def retime() -> Dict[str, Any]:
        try:
            answer = r.tool("timeline", "edit_as_copy", {
                "edits": [{"timeline_item_id": uid(item), **edit} for item, (_, edit, _) in zip(placed, rows)],
                "revision_name": "Round copy speed v2"})
        except ToolError as exc:
            return {"error": exc.code, "message": exc.args[-1] if exc.args else None}
        copy = r.project.GetCurrentTimeline()
        return {"status": answer["operation"]["status"], "current": copy.GetName(), "items": state(copy)}

    wanted = {"status": "done", "current": "Round copy speed v2",
              "items": [[place * 30, *after] for place, (_, _, after) in enumerate(rows)] + before[len(rows):]}
    if r.check("copy_speed: forwards, backwards, a freeze and a ramp in one call, every clip in its place", retime, wanted) != wanted:
        return
    copy = r.project.GetCurrentTimeline()
    for place, (source_in, edit, (length, _)) in enumerate(rows):
        steps = (0, 1, 2, 3, 12, 13, length - 1)
        r.check(f"copy_speed: the source frames shown {steps} frames in, from {source_in}, {edit}",
                lambda place=place, steps=steps: [shown_frame(r, copy, place * 30 + at, folder, frames) for at in steps],
                [planned(source_in, edit, length, at) for at in steps])
    r.check("copy_speed: the graded clip keeps its nodes", lambda: items_of(copy)[0].GetNodeGraph().GetNumNodes(),
            placed[0].GetNodeGraph().GetNumNodes())
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.check("copy_speed: the original is untouched", lambda: state(timeline), before)


def make_chirp(folder: Path) -> Path:
    """A clip whose sound rises 400 Hz a second from 400 Hz: its pitch says which source frame is playing."""
    path = folder / "chirp.mov"
    run_tree(["ffmpeg", "-hide_banner", "-loglevel", "error",
              "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={SECONDS}",
              "-f", "lavfi", "-i", f"aevalsrc='0.5*sin(2*PI*(400*t+200*t*t))':s=48000:d={SECONDS}",
              "-c:a", "pcm_s16le", "-c:v", "prores_ks", "-profile:v", "0", "-pix_fmt", "yuv422p10le", "-n", str(path)],
             timeout=120, check=True, capture_output=True)
    return path


def pitch(samples: Sequence[int], rate: int) -> Optional[float]:
    """Hz from the upward zero crossings, each placed between its two samples; None for silence."""
    if not samples or max(map(abs, samples)) < 200:
        return None
    ups = [n + samples[n] / (samples[n] - samples[n + 1]) for n in range(len(samples) - 1)
           if samples[n] < 0 <= samples[n + 1]]
    return (len(ups) - 1) * rate / (ups[-1] - ups[0]) if len(ups) > 2 else None


def heard_frames(r: Round, folder: Path, offsets: Sequence[int]) -> List[Optional[float]]:
    """The source frame of the chirp heard in the 50 ms from each offset into the current timeline (None for
    silence), from a render of its sound."""
    import array

    r.must_be_ours()
    project, rate = r.project, 48000
    if not project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(folder), "CustomName": "heard",
                                      "ExportVideo": False, "ExportAudio": True, "AudioCodec": "lpcm",
                                      "AudioBitDepth": 16, "AudioSampleRate": rate}):
        raise Skip("this build did not take the settings for a render of the sound alone")
    job = project.AddRenderJob()
    try:
        r.must_be_ours()
        if not job or not project.StartRendering([job]):
            raise Skip("the render of the sound did not start")
        end = time.monotonic() + 60
        while project.IsRenderingInProgress():
            if time.monotonic() > end:
                project.StopRendering()
                raise AssertionError("the render of the sound did not end")
            time.sleep(0.2)
    finally:
        if job:
            project.DeleteRenderJob(job)
    made = [path for path in folder.iterdir() if path.name.startswith("heard")]
    if len(made) != 1:
        raise AssertionError(f"the render left {len(made)} files")
    done = run_tree(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(made[0]), "-ac", "1", "-ar", str(rate),
                     "-f", "s16le", "-"], timeout=60, check=True, capture_output=True)
    sound = array.array("h", done.stdout)
    found = [pitch(sound[offset * rate // 24:offset * rate // 24 + rate // 20], rate) for offset in offsets]
    return [None if hz is None else (hz - 400) / 400 * 24 for hz in found]


@section
def copy_speed_sound(r: Round) -> None:
    """A clip and its linked sound at another speed through timeline edit_as_copy: both keep their place and
    link, and the sound rendered comes from the source frames the picture shows."""
    folder = r.folder / "copy_speed_sound"
    folder.mkdir()
    chirp = make_chirp(folder)
    r.tool("media_pool", "safe_import_media", {"paths": [str(chirp)]})
    clip = next(each for each in r.project.GetMediaPool().GetRootFolder().GetClipList()
                if Path(str(each.GetClipProperty("File Path"))).stem == "chirp")
    r.clips["chirp"] = clip
    timeline = r.timeline("Round copy speed sound")
    # source in-point, the edit, [length, in-point] after it, the source frame t frames in
    rows = [(12, {}, [24, 12], lambda t: 12 + t),
            (12, {"speed_percent": 200}, [24, 6], lambda t: 12 + 2 * t),
            (10, {"speed_percent": 75}, [24, 13], lambda t: 10 + 0.75 * t),
            (12, {"speed_percent": 50, "speed_keeps": "frames"}, [48, 24], lambda t: 12 + 0.5 * t),
            (12, {"speed_percent": -100}, [24, 60], lambda t: 36 - t),
            (12, {"speed_ramp": [{"frames": 12, "percent": 50}, {"frames": 14, "percent": 200}]}, [26, 0],
             lambda t: 12 + (t / 2 if t < 12 else 6 + 2 * (t - 12))),
            (40, {"speed_percent": 0}, [24, 0], lambda t: None)]
    for place, (source_in, *_) in enumerate(rows):
        r.put("chirp", place * 60, source_in, source_in + 24)

    def state(tl: Any, kind: str) -> List[List[int]]:
        return [[item.GetStart() - tl.GetStartFrame(), item.GetDuration(), item.GetLeftOffset()]
                for item in items_of(tl, kind)]

    def linked(tl: Any) -> List[List[int]]:
        return [[other.GetStart() - tl.GetStartFrame() for other in item.GetLinkedItems() or []]
                for item in items_of(tl, "audio")]

    before = {kind: state(timeline, kind) for kind in ("video", "audio")}
    placed = items_of(timeline)
    if [len(rows) for rows in before.values()] != [len(rows)] * 2:
        raise AssertionError(f"the clips came with {len(before['audio'])} of {len(rows)} sounds")
    # One is named by its sound; the picture linked to it follows.
    named = [items_of(timeline, "audio")[1] if place == 1 else item for place, item in enumerate(placed)]
    wanted = [[place * 60, *after] for place, (_, _, after, _) in enumerate(rows)]

    def retime() -> Dict[str, Any]:
        answer = r.tool("timeline", "edit_as_copy", {
            "edits": [{"timeline_item_id": uid(item), **edit} for item, (_, edit, *_) in zip(named, rows) if edit],
            "revision_name": "Round copy speed sound v2"})
        copy = r.project.GetCurrentTimeline()
        return {"status": answer["operation"]["status"], "current": copy.GetName(),
                "video": state(copy, "video"), "audio": state(copy, "audio"), "linked": linked(copy)}

    done = {"status": "done", "current": "Round copy speed sound v2", "video": wanted, "audio": wanted,
            "linked": [[place * 60] for place in range(len(rows))]}
    if r.check("copy_speed_sound: picture and sound change together and stay linked", retime, done) == done:
        steps = (2, 8, 14, 20)
        offsets = [place * 60 + step for place in range(len(rows)) for step in steps]

        def compare() -> List[str]:
            heard, wrong = heard_frames(r, folder, offsets), []
            for n, got in enumerate(heard):
                (source_in, edit, _, at), step = rows[n // len(steps)], steps[n % len(steps)]
                plan = at(step + 0.6)  # the middle of the 50 ms
                if (got is None) != (plan is None) or (plan is not None and abs(got - plan) > 1):
                    wrong.append(f"{edit or 'untouched'} from {source_in}, {step} frames in: "
                                 f"planned {plan}, heard {got}")
            return wrong

        r.check("copy_speed_sound: the sound rendered is the planned source, to one frame; a freeze is silent",
                compare, [], limit=SLOW)
    r.tool("timeline", "set_current", {"id": uid(timeline)})
    r.check("copy_speed_sound: the original is untouched",
            lambda: {kind: state(timeline, kind) for kind in ("video", "audio")}, before)


@section
def smart_bin(r: Round) -> None:
    """media_pool create_smart_bin makes one through Resolve's dialog; a name it has or refuses makes none."""
    if sys.platform != "darwin":
        raise Skip("the dialog is worked through System Events: macOS only")
    r.page("edit")
    name, text = "Round Prøbe & 1", "film & <1> \"x\""

    def bins() -> List[List[Optional[str]]]:
        listed = r.tool("media_pool", "list_smart_bins")["smart_bins"]
        return [[each["name"], each["file_name_contains"]] for each in listed]

    r.check("smart_bin: a new project has none", bins, [])
    r.check("smart_bin: made as asked, and the page is put back",
            lambda: [r.tool("media_pool", "create_smart_bin", {"name": name, "contains": text})
                     ["smart_bin"]["file_name_contains"], r.resolve.GetCurrentPage()], [text, "edit"], limit=SLOW)
    r.check("smart_bin: a name that is taken is refused",
            lambda: r.says("media_pool", "create_smart_bin", {"name": name, "contains": "b"})[0], "SMART_BIN_EXISTS")
    r.check("smart_bin: a name Resolve refuses is refused first",
            lambda: r.says("media_pool", "create_smart_bin", {"name": "a/b", "contains": "b"})[0], "INVALID_PARAMETER")

    def past_the_check() -> List[Any]:
        # The dialog's own refusal, with the check before it left out.
        from src.utils import resolve_smart_bin
        r.page("media")
        got = resolve_smart_bin.create("a/b", "b")
        return [got["created"], got["dialog_open"], got["may_exist"], "did not take" in (got["error"] or "")]

    r.check("smart_bin: a name the dialog does not take is cancelled", past_the_check, [False, False, False, True],
            limit=SLOW)

    def elsewhere() -> List[Any]:
        from src.utils import resolve_smart_bin
        r.page("deliver")
        got = resolve_smart_bin.create("Round elsewhere", "b")
        return [got["created"], got["dialog_open"], got["may_exist"], bool(got["error"])]  # disabled, or nothing opens

    r.check("smart_bin: no dialog on the Deliver page is reported", elsewhere, [False, False, False, True], limit=SLOW)
    r.page("edit")
    r.check("smart_bin: one bin at the end", bins, [[name, text]])


_OPEN_DIALOG = """on run argv
  tell application "System Events"
    set p to first process whose unix id is (item 1 of argv as integer)
    set i to first menu item of menu 1 of menu bar item (item 2 of argv) of menu bar 1 of p whose name starts with (item 3 of argv)
    if enabled of i is false then return "disabled"
    click i
    if (count of argv) > 3 then
      repeat 40 times
        delay 0.2
        set ds to (windows of p whose name is "Smart Bin")
        if (count of ds) > 0 then
          repeat with f in (text fields of item 1 of ds)
            set value of f to (item 4 of argv)
            if (value of f as text) is (item 4 of argv) then return "typed"
          end repeat
          return "not typed"
        end if
      end repeat
    end if
    return "clicked"
  end tell
end run"""


def open_dialog(menu: str, item: str, typed: Optional[str] = None) -> List[str]:
    """Open a dialog from Resolve's menu; for Smart Bin, with a text in its first field when given
    (New Timeline Properties keeps no text set this way).
    The titles of the dialogs open then."""
    from src.utils import resolve_focus, resolve_ui_state

    pid, why = resolve_focus.target_pid()
    if pid is None:
        raise RuntimeError(why)
    done = subprocess.run(["osascript", "-e", _OPEN_DIALOG, str(pid), menu, item, *([typed] if typed else [])],
                          capture_output=True, text=True, timeout=20)
    said = done.stdout.strip()
    if said != ("typed" if typed else "clicked"):
        raise RuntimeError(f"{menu} > {item}: {said or done.stderr.strip()}")
    deadline = time.monotonic() + 10
    while True:
        titles = [each["title"] for each in resolve_ui_state.read().get("dialogs", [])]
        if titles or time.monotonic() > deadline:
            return titles
        time.sleep(0.3)


def put_in_front(resolve_too: bool) -> bool:
    """Resolve in front, or Finder, which leaves Resolve behind it. True once it is so."""
    from src.utils import resolve_focus, resolve_ui_state

    if resolve_too:
        resolve_focus.activate()
    else:
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
                        '(first process whose name is "Finder") to true'], capture_output=True, timeout=10)
    deadline = time.monotonic() + 5
    while resolve_ui_state.read().get("frontmost") is not resolve_too:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


@section
def close_dialog(r: Round) -> None:
    """resolve_control close_dialog cancels a dialog on its list, and Resolve answers again; no other is touched."""
    if sys.platform != "darwin":
        raise Skip("the dialogs are worked through System Events: macOS only")
    from src.utils import resolve_dialog_close, resolve_ui_state

    if not resolve_ui_state.read().get("windows"):
        raise Skip("Resolve's window cannot be seen: the screen may be locked")
    count = r.project.GetTimelineCount()

    def close(title: str) -> str:
        return r.says("resolve_control", "close_dialog", {"title": title})[0]

    def round_trip(page: str, menu: str, item: str, title: str, typed: Optional[str] = None) -> List[Any]:
        # Resolve can come to the front by itself here, and close_dialog refuses then.
        r.page(page)
        put_in_front(False)
        opened = open_dialog(menu, item, typed)
        put_in_front(False)
        return [opened, close(title), bool(r.resolve.GetCurrentPage()), r.project.GetTimelineCount()]

    def smart_bins() -> List[Optional[str]]:
        return [each["name"] for each in r.tool("media_pool", "list_smart_bins")["smart_bins"]]

    bins = smart_bins()  # the whole round has made one by now
    r.check("close_dialog: none is open", lambda: close("Preferences"), "NO_DIALOG")
    try:
        for page, menu, item, title in (("media", "File", "New Smart Bin", "Smart Bin"),
                                        ("edit", "File", "Project Settings", "Project Settings"),
                                        ("edit", "File", "New Timeline", "New Timeline Properties"),
                                        ("edit", "DaVinci Resolve", "Preferences", "Preferences")):
            r.check(f"close_dialog: {title}", lambda: round_trip(page, menu, item, title), [[title], "ok", True, count],
                    limit=SLOW)
        r.check("close_dialog: one with something typed in it",
                lambda: round_trip("media", "File", "New Smart Bin", "Smart Bin", "Round typed"),
                [["Smart Bin"], "ok", True, count], limit=SLOW)
        r.check("close_dialog: no Smart Bin was made", smart_bins, bins, limit=SLOW)

        def refusals() -> List[Any]:
            opened = open_dialog("DaVinci Resolve", "Preferences")
            put_in_front(True)
            in_front = close("Preferences")
            put_in_front(False)
            other = close("Project Settings")
            still = [each["title"] for each in resolve_ui_state.read()["dialogs"]]
            return [opened, in_front, other, still, close("Preferences")]

        r.check("close_dialog: with Resolve in front, or another title than the open one, nothing is clicked", refusals,
                [["Preferences"], "RESOLVE_IN_FRONT", "DIALOG_NOT_KNOWN", ["Preferences"], "ok"], limit=SLOW)
    finally:
        put_in_front(False)
        for each in resolve_ui_state.read().get("dialogs", []):
            resolve_dialog_close.cancel(each["title"])


@section
def isolated(r: Round) -> None:
    """The connection in a process of its own: same answers, its cost, and what is left of it after its end."""
    from src.utils import resolve_isolated

    timeline = r.timeline("Round isolated")
    r.put("film24", 0, media_type=1)

    def facts(resolve: Any) -> Dict[str, Any]:
        project = resolve.GetProjectManager().GetCurrentProject()
        return {"version": resolve.GetVersionString(), "project": uid(project),
                "timelines": sorted(str(uid(each)) for each in timelines_of(project))}

    def milliseconds(resolve: Any) -> float:
        began = time.monotonic()
        for _ in range(50):
            resolve.GetVersionString()
        return round((time.monotonic() - began) * 1000 / 50, 2)

    try:
        r.check("isolated: it connects", lambda: bool(resolve_isolated.connect()), True)
        other = resolve_isolated.connect()  # the same process
        if other is None:
            return
        r.check("isolated: the same answers", lambda: facts(other), facts(r.resolve))

        def marker() -> bool:
            r.must_be_ours()
            there = other.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
            return bool(there.AddMarker(5, "Green", "isolated", "", 1, "")) and any(
                row.get("name") == "isolated" for row in (timeline.GetMarkers() or {}).values())

        r.check("isolated: a marker set through it is there", marker, True)
        r.measure("isolated: milliseconds a call, direct and isolated",
                  lambda: [milliseconds(r.resolve), milliseconds(other)])

        def after_the_end() -> str:
            resolve_isolated.close()
            try:
                return f"answered {other.GetVersionString()}"
            except Exception as exc:
                return str(getattr(exc, "code", type(exc).__name__))

        r.check("isolated: an object of the ended process is refused", after_the_end, "stale_handle")
        r.check("isolated: the next connection answers", lambda: facts(resolve_isolated.connect()), facts(r.resolve))
        r.check("isolated: the direct connection still answers", lambda: bool(r.resolve.GetVersionString()), True)
    finally:
        resolve_isolated.close()


def restart(r: Round) -> None:
    """Quit Resolve through the server and start it again. Runs after the user's project is back."""
    version = r.resolve.GetVersionString()
    manager = r.resolve.GetProjectManager()
    project = manager.GetCurrentProject()
    name, project_id = project.GetName(), uid(project)
    # Resolve opens no project of the user's when it starts, so the way to it is noted first.
    folders: List[str] = []
    navigable = all(callable(getattr(manager, each, None))
                    for each in ("GotoParentFolder", "GotoRootFolder", "OpenFolder", "GetCurrentFolder"))
    while navigable:
        here = manager.GetCurrentFolder()
        if not manager.GotoParentFolder():
            break
        folders.insert(0, here)
    for each in folders:
        manager.OpenFolder(each)

    def quit_it() -> bool:
        answer = r.server.resolve_control("quit", {})
        if not answer.get("success"):
            raise ToolError("QUIT", str(answer.get("error")))
        return answer.get("exited")

    if r.check("restart: Resolve quits and its process is gone", quit_it, True, limit=SLOW) is not True:
        return

    def start_it() -> str:
        r.server._launch_resolve = r.launcher
        answer = r.server.resolve_control("launch", {})
        if not answer.get("success"):
            raise ToolError("LAUNCH", str(answer.get("error")))
        r.resolve = r.server.get_resolve()
        return r.resolve.GetVersionString()

    if r.check("restart: the same Resolve starts again", start_it, version, limit=SLOW) != version:
        return

    def reopened() -> Optional[str]:
        manager = r.resolve.GetProjectManager()
        current = manager.GetCurrentProject()
        if current is None or (current.GetName() == disposable_project.UNSAVED_DEFAULT_PROJECT
                               and not disposable_project._has_content(current)):
            if navigable:
                manager.GotoRootFolder()
            if all(manager.OpenFolder(each) for each in folders):
                manager.LoadProject(name)
        return uid(manager.GetCurrentProject())

    r.check("restart: the user's project is opened again", reopened, project_id, limit=SLOW)


ASK_FOR["restart"] = restart


# -- begin and end ----------------------------------------------------------------


def _never_launch(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("the live round never starts Resolve")


def connect() -> Tuple[Any, Any, Any]:
    """(server, resolve or None, the server's launcher). Connects to a Resolve that is running, never starts one."""
    from src.utils.mcp_import_stubs import install_mcp_stubs

    install_mcp_stubs(stdio_note="stdio_server is not used by this live harness")
    import src.server as server

    launcher, server._launch_resolve = server._launch_resolve, _never_launch
    return server, server._try_connect(), launcher


def set_up(r: Round) -> None:
    """The clips, in the disposable project."""
    def brought_in() -> Dict[str, float]:
        r.tool("media_pool", "safe_import_media", {"paths": [str(path) for path in r.paths.values()]})
        for clip in r.project.GetMediaPool().GetRootFolder().GetClipList() or []:
            r.clips[Path(str(clip.GetClipProperty("File Path"))).stem] = clip
        return {clip.name: r.clips[clip.name].GetClipProperty("FPS") for clip in CLIPS if clip.name in r.clips}

    r.check("set up: the clips and their rates", brought_in, {clip.name: clip.fps for clip in CLIPS}, limit=SLOW)
    if len(r.clips) != len(CLIPS):
        raise Stop("the test clips are not in the project")


def put_back(r: Round, before: Before) -> None:
    """Remove what was made, and show the user what was on the screen. Each part is checked."""
    resolve, manager = r.resolve, r.resolve.GetProjectManager()

    def project() -> Optional[str]:
        current = manager.GetCurrentProject()
        if uid(current) != before.project and current and current.GetName() == disposable_project.UNSAVED_DEFAULT_PROJECT:
            if not disposable_project._has_content(current):
                manager.LoadProject(before.name)
        return uid(manager.GetCurrentProject())

    r.check("put back: Resolve answers", lambda: bool(resolve.GetVersionString()), True)
    if r.scratch.created:
        r.check("put back: the disposable project is deleted", r.scratch.close, {"success": True}, limit=SLOW,
                explain=lambda got: str(got.get("error")))
    if before.name == disposable_project.UNSAVED_DEFAULT_PROJECT:
        # The round starts on an unsaved Untitled Project only when it is empty, and Resolve gives
        # every new Untitled Project a new id: an empty one is what was there.
        def untitled() -> Dict[str, Any]:
            current = manager.GetCurrentProject()
            return {"name": current and current.GetName(),
                    "empty": bool(current) and not disposable_project._has_content(current)}

        r.check("put back: an empty Untitled Project, as at the start", untitled,
                {"name": disposable_project.UNSAVED_DEFAULT_PROJECT, "empty": True}, limit=SLOW)
        return
    if r.check("put back: the project", project, before.project, limit=SLOW) != before.project:
        return  # another project is open: the user switched, and it is left as it is
    opened = manager.GetCurrentProject()

    def timeline() -> Optional[str]:
        wanted = next((each for each in timelines_of(opened) if uid(each) == before.timeline), None)
        if wanted and uid(opened.GetCurrentTimeline()) != before.timeline:
            resolve_writes.set_current_timeline(opened, wanted)
        return uid(opened.GetCurrentTimeline())

    def playhead() -> Optional[str]:
        current, until = opened.GetCurrentTimeline(), time.monotonic() + 5
        while current.GetCurrentTimecode() != before.timecode and time.monotonic() < until:
            if not current.SetCurrentTimecode(before.timecode):  # right after a page switch it may not take
                time.sleep(0.1)
        return current.GetCurrentTimecode()

    def page() -> Optional[str]:
        page_lock.restore_page(resolve, before.page, what="the live round")
        return resolve.GetCurrentPage()

    r.check("put back: the timeline", timeline, before.timeline)
    r.check("put back: the page", page, before.page)
    if before.timecode:
        r.check("put back: the playhead", playhead, before.timecode)
    r.check("put back: the project is as it was", lambda: content_of(opened), before.content)


def do_sections(r: Round, chosen: Dict[str, Callable[[Round], None]]) -> None:
    for name, function in chosen.items():
        print(f"{name}: {(function.__doc__ or '').splitlines()[0]}", flush=True)
        try:
            r.watch.step(name)
            function(r)
        except Exception as exc:
            r.gave_up(name, exc)


def call_is_out() -> bool:
    """Whether a thread that was given up is still in its call, and may yet come back."""
    return any(thread.name == "live-round" for thread in threading.enumerate())


def watched(r: Round, work: Callable[[], None]) -> bool:
    """Run it in front of the watch. False when it had to be given up; the reason is in the results."""
    if r.watch.run(work):
        error = r.watch.error
        if error is None:
            return True
        why = str(error) if isinstance(error, Stop) else f"{type(error).__name__}: {error}"
    else:
        why = (f"{r.watch.name} did not return within {r.watch.limit:g} s. It was not sent again. Look at Resolve: "
               "it may show a dialog")
    r.results.add(r.watch.name or "the round", r.watch.expected, None, FAIL, why, time.monotonic() - r.watch.began)
    return False


def play(server: Any, resolve: Any, launcher: Any, chosen: List[str], folder: Path, results: Results, rate: str) -> int:
    """One round: look, make the project, run the sections, put everything back."""
    found: List[Before] = []
    paths: Dict[str, Path] = {}

    def prepare() -> None:
        watch.step("look at the open project")
        found.append(look(resolve))
        watch.step("make the test clips", limit=SLOW * 2)
        paths.update(make_media(folder))

    watch = Watch()
    if not watch.run(prepare):
        raise Refused(f"{watch.name} did not finish within {watch.limit:g} s. Resolve may show a dialog")
    if watch.error is not None:
        raise watch.error
    before = found[0]
    scratch = disposable_project.DisposableProject(resolve, "_mcp_round")
    r = Round(server, resolve, scratch, folder, paths, Watch(), results, launcher)
    refused: List[Exception] = []

    def work() -> None:
        r.watch.step("save the open project and make the disposable one", limit=SLOW)
        try:
            if look(resolve).project != before.project:  # it took a while to make the clips
                raise Refused("another project was opened meanwhile")
            scratch.start()
        except (Refused, disposable_project.DisposableProjectRefused) as exc:
            refused.append(exc)
            return
        print(f"working in {scratch.name}", flush=True)
        results.add("the round", "a Resolve to test", {"version": resolve.GetVersionString(), "project": scratch.name},
                    PASS, "", 0)
        if rate != RATE:
            # Resolve reads the rate back as a number and keeps drop frame in a setting of its own (19.1.3.7).
            def project_rate() -> str:
                read = r.project.GetSetting
                fps = frame_math.parse_frame_rate(read("timelineFrameRate"))
                drop = (str(read("timelineFrameRate")).upper().endswith("DF")
                        or str(read("timelineDropFrameTimecode") or "").strip().lower() in ("1", "true"))
                return f"{fps:g}{' DF' if drop else ''}" if fps else str(read("timelineFrameRate"))

            r.setter(f"set up: the project at {rate}", "project_settings", "set_setting",
                     {"name": "timelineFrameRate", "value": rate}, project_rate, rate)
        set_up(r)
        do_sections(r, {name: SECTIONS[name] for name in SECTIONS if name in chosen})

    finished = watched(r, work)
    r.watch = Watch(stoppable=False)  # the old one lets nothing more through
    restored = watched(r, lambda: put_back(r, before))
    if refused:
        raise refused[0]
    restored = restored and not any(row["result"] == FAIL and row["name"].startswith("put back")
                                    for row in results.rows)
    if scratch.created:
        print(f"LEFT BEHIND: the project {scratch.name}. Delete it in the Project Manager.", flush=True)
    extra = {name: ASK_FOR[name] for name in ASK_FOR if name in chosen}
    if extra and finished and restored:
        r.watch = Watch()
        finished = watched(r, lambda: do_sections(r, extra))
        r.watch = Watch(stoppable=False)
        restored = watched(r, lambda: after_restart(r, before))
    if not finished or not restored:
        return STOPPED
    return FAILED if results.count(FAIL) else OK


def after_restart(r: Round, before: Before) -> None:
    """A new Resolve opens no project, or an empty one."""
    manager = r.resolve.GetProjectManager()
    if not manager.GetCurrentProject():
        r.check("put back: the project is loaded", lambda: bool(manager.LoadProject(before.name)), True, limit=SLOW)
    put_back(r, before)


def arguments(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--run", action="store_true", help="really do it, in the Resolve that is running")
    parser.add_argument("--list", action="store_true", help="name the sections and stop")
    parser.add_argument("--only", metavar="A,B", help="only these sections, in the order of --list")
    parser.add_argument("--project-rate", default=RATE, choices=(RATE, DROP_RATE),
                        help="frame rate of the disposable project")
    parser.add_argument("--results", type=Path, help="the results file (default: a new one in logs/live-runs)")
    args = parser.parse_args(argv)
    args.sections = [name.strip() for name in args.only.split(",") if name.strip()] if args.only else list(SECTIONS)
    unknown = sorted(set(args.sections) - set(SECTIONS) - set(ASK_FOR))
    if unknown or not args.sections:
        parser.error(f"no such section: {', '.join(unknown) or args.only!r}. There are: "
                     f"{', '.join([*SECTIONS, *ASK_FOR])}")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = arguments(argv)
    if args.list:
        for name, function in {**SECTIONS, **ASK_FOR}.items():
            asked = " Only when it is named." if name in ASK_FOR else ""
            print(f"{name:<13}{(function.__doc__ or '').splitlines()[0]}{asked}")
        return OK
    if not args.run:
        print("REFUSED: this switches Resolve to another project. Save your work, then add --run.")
        return REFUSED
    folder = Path(tempfile.mkdtemp(prefix="mcp-live-round-")).resolve()
    results: Optional[Results] = None
    try:
        disposable_project.make_disposable_dir(folder)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = args.results or REPO / "logs" / "live-runs" / f"live-safety-{stamp}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Before the server is imported: its records stay out of the user's. Its log is kept beside the results.
        os.environ.update(contained_state(folder), RESOLVE_MCP_LOG_FILE=str(path.with_suffix(".log")))
        server, resolve, launcher = connect()
        if not resolve:
            raise Refused("no Resolve answers. Start it, open a project, and set Preferences > General > External "
                          "scripting to Local")
        results = Results(path)
        code = play(server, resolve, launcher, args.sections, folder, results, args.project_rate)
        print(f"{results.count(PASS)} passed, {results.count(FAIL)} failed, {results.count(SKIPPED)} skipped. "
              f"Results: {results.path}")
        return code
    except (Refused, disposable_project.DisposableProjectRefused) as exc:
        print(f"REFUSED: {exc}.")
        return REFUSED
    except Stop as exc:
        print(f"STOPPED: {exc}. Nothing was changed.")
        return STOPPED
    finally:
        if results:
            results.close()
        if not call_is_out():  # closing a database that another thread is using crashes Python
            from src.utils import timeline_brain_db

            timeline_brain_db.close_all()  # Windows cannot delete an open file
        if not disposable_project.remove_disposable_dir(folder):
            print(f"LEFT BEHIND: the folder {folder}")


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    if call_is_out():
        os._exit(code)  # a call is still out, and an ordinary exit could wait for it
    raise SystemExit(code)
