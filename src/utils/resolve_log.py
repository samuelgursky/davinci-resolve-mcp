"""Read DaVinci Resolve's own log, without asking Resolve anything.

The scripting API answers nothing while a dialog is up or a call is parked. The
log goes on being written by the rest of the application, so its tail says what
Resolve was last seen doing, and since when.

Three limits hold for everything here:

* Only recognised facts leave this module. A line that is not recognised is
  counted or ignored, never repeated: the log holds project names, paths and
  addresses, and an answer goes to an AI model that may run elsewhere.
* Every fact carries its age.
* A quiet log proves nothing. Resolve can be idle, parked behind a dialog or
  hung, and writes no line in any of the three. Nothing here says "idle".

The line format was measured on the builds in FORMAT_SEEN_ON. Anything else is
answered with "unknown" when it does not look the same.
"""
from __future__ import annotations

import ntpath
import os
import platform
import re
import stat
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

#: Builds whose log and settings files were looked at.
FORMAT_SEEN_ON = ("19.1.3.7 on macOS",)

#: Points the reader at another folder. The test suite uses it, so that no test
#: reads the developer's real log. Resolve's own BMD_RESOLVE_LOGS_DIR is not
#: followed: it moves the archive folder but not the main log.
ENV_LOG_DIR = "RESOLVE_MCP_RESOLVE_LOG_DIR"

#: macOS was looked at; the other two are the documented places. A wrong guess
#: reads as "unknown".
LOG_DIRS = {
    "darwin": ("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/logs",),
    "windows": ("%APPDATA%/Blackmagic Design/DaVinci Resolve/Support/logs",),
    "linux": ("~/.local/share/DaVinciResolve/logs",),
}

#: The first holds the current session from its start; the second is rotated.
LOG_FILES = ("ResolveDebug.txt", "davinci_resolve.log")

TAIL_BYTES = 2 * 1024 * 1024
EVIDENCE_TAIL_BYTES = 128 * 1024
_HEAD_BYTES = 4096
#: Clip read errors this long before a failed render are reported with it.
_NEAR_SECONDS = 10.0
_RECENT_FAILURE_SECONDS = 600.0

QUIET_NOTE = "A quiet log does not show whether Resolve is idle, waiting on a dialog, or hung."

_LINE = re.compile(
    r"^\S+\s*\|\s*([\w.]{1,40})\s*\|\s*([A-Z]{3,8})\s*\|\s*"
    r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3})\s*\|\s?(.*)$"
)
_VERSION = re.compile(r"^Running DaVinci Resolve(?: Studio)? v(\d+(?:\.\d+){1,3})")
_FAILED = re.compile(r"^Render Error: ")
_FAILED_JOB = re.compile(r"\bRender Job (\d+) Failed\b")
_FAILED_FILE = re.compile(
    r"error string: (Full resolution media not found|Error decoding full resolution media(?: and proxy)?)"
    r" for (.+) at (\d\d:\d\d:\d\d[:;]\d\d)\.?\s*$"
)
_RECORDING_ERROR = re.compile(r"^Error occured during recording of (.+) : ([^:]+?)\.?\s*$")
_RECORDING_REASONS = ("Unknown error", "Cancelled")
_CLIP_FRAME = re.compile(r"^Failed to read clip frame (-?\d+) \(valid range (-?\d+) - (-?\d+)\)")

#: (event, component, message, names of the captured numbers)
_EVENTS: Tuple[Tuple[str, str, "re.Pattern[str]", Tuple[str, ...]], ...] = tuple(
    (name, component, re.compile(message), fields) for name, component, message, fields in (
        ("page_changed", "SyManager.Signals", r"^Main view page is changed to (\d+)\s*$", ("page_code",)),
        ("project_changed", "SyManager.Signals", r"^Current project pointer changed to ", ()),
        ("timeline_changed", "SyManager.Signals", r"^Current timeline pointer ", ()),
        ("project_save_started", "SyManager.ProjectManager", r"^Start saving project ", ()),
        ("project_save_finished", "SyManager.ProjectManager", r"^Saving project took (\d+) ms", ("took_ms",)),
        ("database_transaction_open", "SyManager.ActionExecutor", r"^Database transaction is ongoing\b", ()),
        ("database_transaction_closed", "SyManager.ActionExecutor", r"^Database transaction completed\b", ()),
        ("recording_finished", "GsManager", r"^Finished recording (\d+) frames", ("frames",)),
        ("recording_cancelled", "GsManager", r"^Recording cancelled after (\d+) frames", ("frames",)),
        ("color_playback_started", "UI.MainViewer.Transport", r"^Color Page playback has started", ()),
        ("color_playback_stopped", "UI.MainViewer.Transport", r"^Color Page playback has stopped", ()),
        ("import_started", "SmLogger", r"^Import Log \([^)]*\) - Start importing ", ()),
        ("sleep_started", "BtCommon", r"^Entering sleep mode", ()),
        ("sleep_ended", "BtCommon", r"^Exiting sleep mode", ()),
    )
)
#: What begins with one line and ends with another: (first, last, in words).
_PAIRS = (
    ("project_save_started", "project_save_finished", "project save"),
    ("database_transaction_open", "database_transaction_closed", "database transaction"),
)


def shown_path(path: str) -> str:
    """The path with the home folder as ``~``, so an answer does not carry the user's name."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if home not in ("", "~") and path.startswith(home + os.sep) else path


def unknown(reason: str, source: Optional[str] = None) -> Dict[str, Any]:
    return {"status": "unknown", "reason": reason, "source": source, "age_seconds": None}


def age(at: Optional[float], now: float) -> Optional[float]:
    """Seconds since ``at``; None when it lies in the future (a clock or time zone change)."""
    if at is None or now - at < -2.0:
        return None
    return round(max(0.0, now - at), 1)


def read_piece(path: str, limit: int, from_end: bool = False) -> Tuple[bytes, float, bool]:
    """(at most ``limit`` bytes, modification time, whether that is the whole file).

    Raises OSError, also for anything that is not a regular file: opening a
    pipe would block.
    """
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError("not a regular file")
    with open(path, "rb") as handle:
        st = os.fstat(handle.fileno())
        if from_end and st.st_size > limit:
            handle.seek(st.st_size - limit)
        return handle.read(limit), st.st_mtime, st.st_size <= limit


def _find_log() -> Optional[str]:
    override = os.environ.get(ENV_LOG_DIR, "").strip()
    folders = (override,) if override else LOG_DIRS.get(platform.system().lower(), ())
    found: List[Tuple[float, str]] = []
    for folder in folders:
        for name in LOG_FILES:
            path = os.path.join(os.path.expanduser(os.path.expandvars(folder)), name)
            try:
                found.append((os.stat(path).st_mtime, path))
            except OSError:
                continue
    if not found:
        return None
    newest = max(at for at, _ in found)
    # Both get the same lines; the session log is preferred unless it fell behind.
    return next(path for at, path in found if newest - at < 60.0)


def _parse(line: str) -> Optional[Tuple[str, str, float, str]]:
    match = _LINE.match(line)
    if not match:
        return None
    component, level, stamp, millis, message = match.groups()
    try:
        at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp() + int(millis) / 1000.0
    except (ValueError, OverflowError, OSError):
        return None
    return component, level, at, message


def normal_version(text: str) -> str:
    """19.1.3.0007 as 19.1.3.7, the way the API spells it."""
    return ".".join(str(int(part)) for part in text.split("."))


def _version_at_start(path: str) -> Optional[str]:
    try:
        head, _, _ = read_piece(path, _HEAD_BYTES)
    except OSError:
        return None
    for line in head.decode("utf-8", "replace").splitlines():
        parsed = _parse(line)
        match = _VERSION.match(parsed[3]) if parsed else None
        if match:
            return normal_version(match.group(1))
    return None


def _failure(message: str, at: float, clip_frame: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    job, named = _FAILED_JOB.search(message), _FAILED_FILE.search(message)
    failure: Dict[str, Any] = {
        "at": at,
        "job_number": int(job.group(1)) if job else None,
        "reason": named.group(1) if named else "unrecognised: read it in the log file named in source",
        "file": ntpath.basename(named.group(2)) if named else None,
        "timecode": named.group(3) if named else None,
    }
    if clip_frame and 0 <= at - clip_frame["at"] <= _NEAR_SECONDS:
        failure["clip_frame_unreadable"] = clip_frame["frame"]
        failure["clip_frames_valid"] = clip_frame["valid"]
    return failure


def _scan(text: str) -> Dict[str, Any]:
    """Latest occurrence of every recognised event, with absolute times."""
    events: Dict[str, Dict[str, Any]] = {}
    open_since: Dict[str, float] = {}
    failure = recording_error = clip_frame = first = last = version = None
    errors = 0
    for line in text.splitlines():
        parsed = _parse(line)
        if parsed is None:
            continue
        component, level, at, message = parsed
        last = {"at": at, "component": component, "level": level}
        first = at if first is None else first
        if component == "Main":
            match = _VERSION.match(message)
            if match:  # a new session: what the previous one left open is gone
                version = normal_version(match.group(1))
                open_since.clear()
        elif component == "UI" and _FAILED.match(message):
            failure = _failure(message, at, clip_frame)
        elif component == "Task":
            match = _RECORDING_ERROR.match(message)
            if match:
                errors += 1
                reason = match.group(2)
                recording_error = {"at": at, "file": ntpath.basename(match.group(1)),
                                   "reason": reason if reason in _RECORDING_REASONS else "unrecognised"}
        elif component == "IO":
            match = _CLIP_FRAME.match(message)
            if match:
                clip_frame = {"at": at, "frame": int(match.group(1)),
                              "valid": [int(match.group(2)), int(match.group(3))]}
        for name, wanted, pattern, fields in _EVENTS:
            if component != wanted:
                continue
            match = pattern.match(message)
            if not match:
                continue
            events[name] = {"at": at, **{k: int(v) for k, v in zip(fields, match.groups())}}
            for begin, end, _ in _PAIRS:
                if name == begin:
                    open_since.setdefault(begin, at)
                elif name == end:
                    open_since.pop(begin, None)
            break
    if recording_error:
        recording_error["count_seen"] = errors
    return {"events": events, "open_since": open_since, "failure": failure, "recording_error": recording_error,
            "first": first, "last": last, "version": version}


def _aged(fact: Optional[Dict[str, Any]], now: float) -> Optional[Dict[str, Any]]:
    if fact is None:
        return None
    return {"age_seconds": age(fact["at"], now), **{k: v for k, v in fact.items() if k != "at"}}


def read(now: Optional[float] = None, tail_bytes: int = TAIL_BYTES) -> Dict[str, Any]:
    """What the tail of the log says. ``status`` is "unknown" without a readable log."""
    now = time.time() if now is None else now
    path = _find_log()
    if path is None:
        return unknown("No Resolve log was found where this system keeps it.")
    source = shown_path(path)
    try:
        data, modified, whole = read_piece(path, tail_bytes, from_end=True)
    except OSError as exc:
        return unknown(f"The log could not be read ({exc.strerror or 'not a regular file'}).", source)
    text = data.decode("utf-8", "replace")
    if not whole:
        text = text.partition("\n")[2]  # the first line is cut
    found = _scan(text)
    if found["last"] is None:
        return unknown("The log has no line in the format this reader knows.", source)
    version = found["version"] or _version_at_start(path)
    written = max(modified, found["last"]["at"]) if found["last"]["at"] <= now + 2.0 else modified
    return {
        "status": "ok",
        "source": source,
        "age_seconds": age(written, now),
        "last_line": _aged(found["last"], now),
        "reaches_back_seconds": age(found["first"], now),
        "reaches_back_to_start_of_file": whole,
        "resolve_version": version,
        "format_seen_on": list(FORMAT_SEEN_ON),
        "events": {name: _aged(event, now) for name, event in found["events"].items()},
        "unfinished": [{"what": words, "age_seconds": age(found["open_since"][begin], now)}
                       for begin, _, words in _PAIRS if begin in found["open_since"]],
        "last_render_failure": _aged(found["failure"], now),
        "last_recording_error": _aged(found["recording_error"], now),
        "note": QUIET_NOTE,
    }


def sentence(facts: Dict[str, Any]) -> Optional[str]:
    """One line of evidence from `read`, or None when there is none."""
    if facts.get("status") != "ok":
        return None
    parts = []
    if facts["age_seconds"] is not None:
        parts.append(f"Resolve last wrote to its own log {facts['age_seconds']:.0f} s ago.")
    for item in facts["unfinished"]:
        if item["age_seconds"] is not None:
            parts.append(f"A {item['what']} began {item['age_seconds']:.0f} s ago and the log does not show its end.")
    failure = facts["last_render_failure"]
    if failure and failure["age_seconds"] is not None and failure["age_seconds"] <= _RECENT_FAILURE_SECONDS:
        where = f": {failure['reason']}, {failure['file']} at {failure['timecode']}" if failure["file"] else ""
        parts.append(f"A render failed {failure['age_seconds']:.0f} s ago{where}.")
    if not parts:
        return None
    return " ".join(parts + [QUIET_NOTE])


def evidence() -> Optional[str]:
    """`sentence` from a short tail, for an error about Resolve not answering.

    Reads one local file and never raises: the error it goes into matters more.
    """
    from src.utils.resolve_connection import configured_remote_host

    try:
        if configured_remote_host():
            return None  # this computer's log is not that Resolve's
        return sentence(read(tail_bytes=EVIDENCE_TAIL_BYTES))
    except Exception:
        return None
