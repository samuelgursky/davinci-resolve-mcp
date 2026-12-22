"""What can be known about Resolve without asking it.

`observe` puts together the process list, Resolve's log, its settings files,
this server's record of render starts, the target disk and the socket table.
It makes no Resolve call and takes no lock, so it answers while a call is
parked or a dialog is open. Nothing runs in the background: all of it is read
when asked. It never starts, signals or changes anything.
"""
from __future__ import annotations

import os
import platform
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from src.utils import render_start, resolve_isolated, resolve_log, resolve_lua_mailbox, resolve_prefs, resolve_runtime, scripting_ports
from src.utils.render_progress import DEFAULT_STALL_SECONDS
from src.utils.resolve_connection import configured_remote_host

SECTIONS = ("process", "log", "render", "settings", "library", "ports")
_DISK_SECONDS = 2.0

# One entry per folder whose disk has not answered yet, so that asking again
# does not leave another thread waiting on the same dead volume.
_waiting: Dict[str, threading.Thread] = {}
_waiting_lock = threading.Lock()


def _ask_disk(key: str, read: Callable[[], Any], seconds: float = _DISK_SECONDS) -> Tuple[bool, Any]:
    """(answered, result). A dead network volume blocks any read of it for good."""
    box: List[Any] = []

    def run() -> None:
        try:
            box.append(read())
        except Exception:  # an unreadable disk is an answer too
            box.append(None)

    with _waiting_lock:
        before = _waiting.get(key)
        if before is not None and before.is_alive():
            return False, None
        thread = threading.Thread(target=run, name="resolve-observer-disk", daemon=True)
        _waiting[key] = thread
        thread.start()
    thread.join(seconds)
    if not box:
        return False, None
    with _waiting_lock:
        if _waiting.get(key) is thread:
            del _waiting[key]
    return True, box[0]


def _volume(path: str) -> Tuple[Optional[str], Optional[bool]]:
    """(volume named by the path, whether it is there). (None, None) when the path alone cannot tell."""
    system = platform.system().lower()
    if system == "windows":
        drive = os.path.splitdrive(path)[0]
        return (drive, os.path.exists(drive + os.sep)) if drive else (None, None)
    parts = path.split("/")
    if system == "darwin" and len(parts) > 2 and parts[1] == "Volumes" and parts[2]:
        root = "/Volumes/" + parts[2]
        # A folder left behind at the mount point is on the startup disk. The
        # startup disk's own entry there is a link to /, which is a mount.
        return root, os.path.exists(root) and os.path.ismount(os.path.realpath(root))
    return None, None


def _disk_facts(path: str) -> Dict[str, Any]:
    volume, present = _volume(path)
    facts: Dict[str, Any] = {"volume": volume, "volume_present": present, "folder_exists": False,
                             "free_bytes": None, "total_bytes": None}
    if present is False:
        return facts
    folder = path
    while not os.path.isdir(folder):
        parent = os.path.dirname(folder)
        if parent == folder:
            return facts
        folder = parent
    facts["folder_exists"] = folder == path
    usage = shutil.disk_usage(folder)
    facts.update(free_bytes=usage.free, total_bytes=usage.total)
    return facts


def disk(folder: str) -> Dict[str, Any]:
    """Free space and missing volume for a render target folder."""
    shown = resolve_log.shown_path(folder)
    answered, facts = _ask_disk(folder, lambda: _disk_facts(folder))
    if not answered:
        return {**resolve_log.unknown(
            f"The disk did not answer within {_DISK_SECONDS:g} s; a disconnected network volume looks like this.",
            "file system"), "target_folder": shown}
    if facts is None:
        return {**resolve_log.unknown("The disk could not be read.", "file system"), "target_folder": shown}
    return {"status": "ok", "source": "file system", "age_seconds": 0.0, "target_folder": shown, **facts}


def _last_start() -> Optional[Dict[str, Any]]:
    latest = None
    for job_id, starts in render_start.all_starts().items():
        for start in starts:
            at, path = start.get("at"), start.get("path")
            if isinstance(at, (int, float)) and isinstance(path, str) and path and (
                    latest is None or at > latest["at"]):
                latest = {"job_id": job_id, "at": float(at), "path": path}
    return latest


def _newest_output(path: str) -> Optional[float]:
    """When the newest file of the output's type in its folder changed."""
    found = render_start._newest(os.path.dirname(path), os.path.splitext(path)[1].lower())
    return found["newest"] / 1e9 if found.get("scanned") and found.get("newest") else None


def _progress(start: Dict[str, Any], log: Dict[str, Any], running: Optional[bool], now: float) -> Dict[str, Any]:
    """The last render this server started: how long ago, when its output last grew, how it ended."""
    since = resolve_log.age(start["at"], now)
    answered, newest = _ask_disk(start["path"], lambda: _newest_output(start["path"]))
    grew = resolve_log.age(newest, now) if answered and newest and newest >= start["at"] else None
    ended = None
    if log["status"] == "ok" and since is not None:
        ends = [(fact["age_seconds"], word) for fact, word in (
            (log["events"].get("recording_finished"), "finished"),
            (log["events"].get("recording_cancelled"), "cancelled"),
            (log["last_render_failure"], "failed")) if fact and fact["age_seconds"] is not None]
        ends = [end for end in ends if end[0] <= since]
        ended = min(ends) if ends else None
    reaches = log.get("reaches_back_seconds")
    quiet = grew if grew is not None else since
    facts: Dict[str, Any] = {
        "status": "ok", "source": "this server's record of render starts, and the output folder",
        "age_seconds": since, "job_id": start["job_id"], "output_file": os.path.basename(start["path"]),
        "output_last_grew_seconds": grew,
        "log_shows_end": {"how": ended[1], "age_seconds": ended[0]} if ended else None,
        # Only when the whole time since the start was seen: the output stopped and no end was logged.
        "may_be_stalled": bool(
            running and answered and quiet is not None and quiet >= DEFAULT_STALL_SECONDS
            and ended is None and reaches is not None and since is not None and reaches >= since),
    }
    if not answered:
        facts["output_unknown"] = "The output disk did not answer."
    return facts


def render(log: Dict[str, Any], running: Optional[bool], target: Optional[str], now: float) -> Dict[str, Any]:
    start = _last_start()
    path = target or (os.path.dirname(start["path"]) if start else None)
    absent = "No render start is on record here, and no target was given."
    in_log = log["status"] == "ok"

    def from_log(fact: Optional[Dict[str, Any]], missing: str) -> Dict[str, Any]:
        if not in_log:
            return resolve_log.unknown(log["reason"], log["source"])
        if fact is None:
            return resolve_log.unknown(missing, log["source"])
        return {"status": "ok", "source": log["source"], **fact}

    failure = from_log(log.get("last_render_failure"), "The part of the log that was read names no failed render.")
    if failure.get("timecode"):
        failure["note"] = "The timecode is as Resolve wrote it; that it is the timeline's has not been confirmed."
    return {
        "last_failure": failure,
        "last_recording_error": from_log(log.get("last_recording_error"),
                                         "The part of the log that was read shows none."),
        "last_start": _progress(start, log, running, now) if start else resolve_log.unknown(
            "No render start is on record here. One started in Resolve's window is not recorded."),
        "target_disk": disk(path) if path else resolve_log.unknown(absent),
    }


_STATES = {"U": "blocked in the system (often a disk or network volume that does not answer)",
           "D": "blocked in the system (often a disk or network volume that does not answer)",
           "T": "paused", "Z": "dead but not cleaned up", "R": "computing", "S": "waiting", "I": "waiting"}


def process() -> Tuple[Dict[str, Any], Optional[Set[int]]]:
    """(facts, Resolve's process ids or None)."""
    mode = resolve_runtime.runtime_mode()
    if not mode["determinable"]:
        return resolve_log.unknown("The process list could not be read.", "process list"), None
    facts: Dict[str, Any] = {"status": "ok", "source": "process list", "age_seconds": 0.0,
                             "running": mode["running"], "headless": mode["headless"],
                             "instances": mode["instances"], "details": []}
    if not mode["running"]:
        return facts, set()
    pids = {pid for pid in resolve_runtime.running_pids() or set() if pid > 0}
    if pids and platform.system().lower() != "windows":
        text = scripting_ports.run_bounded(
            ["ps", "-o", "pid=,state=,pcpu=", "-p", ",".join(map(str, sorted(pids)))])
        for line in (text or "").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0].isdigit():
                facts["details"].append({"pid": int(fields[0]), "state": _STATES.get(fields[1][:1], "unknown"),
                                         "cpu_percent": fields[2].replace(",", ".")})
    return facts, pids


def _summary(answer: Dict[str, Any]) -> str:
    facts = answer["process"]
    parts = []
    if facts["status"] != "ok":
        parts.append("Whether Resolve is running is unknown.")
    elif not facts["running"]:
        parts.append("Resolve is not running on this computer.")
    else:
        parts.append("Resolve is running.")
        blocked = [d for d in facts["details"] if d["state"].startswith("blocked")]
        if blocked:
            parts.append("Its process is blocked in the system right now.")
    if answer["log"]["status"] != "ok":
        parts.append("Its log could not be used: " + answer["log"]["reason"])
    elif facts.get("running"):
        parts.append(resolve_log.sentence(answer["log"]) or resolve_log.QUIET_NOTE)
    disk_facts, start = answer["render"]["target_disk"], answer["render"]["last_start"]
    if disk_facts.get("volume_present") is False:
        parts.append(f"The render target's volume {disk_facts['volume']} is not there.")
    if start.get("may_be_stalled"):
        parts.append("The last render's output stopped growing and the log shows no end; look at Resolve's window.")
    if answer["ports"].get("warning"):
        parts.append(answer["ports"]["warning"])
    return " ".join(parts)


def target_problem(target: Any) -> Optional[str]:
    """Why ``target`` cannot be looked at, or None."""
    if target is None:
        return None
    if not isinstance(target, str) or not target.strip() or "\0" in target:
        return "target must be a folder path"
    if target[:1] in ("\\", "/") and target[1:2] in ("\\", "/"):
        # Opening one contacts the named server and can hand it the user's sign-in.
        return "target must be on a local or mounted volume, not a network address"
    if not os.path.isabs(os.path.expanduser(target)):
        return "target must be an absolute path"
    return None


def observe(target: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Every section, each fact with its age and source. ``target`` must have passed `target_problem`."""
    # Only there when the connection has a process of its own.
    connection = {"connection": resolve_isolated.status()} if resolve_isolated.enabled() else {}
    # Only there once the user opted in to the unsupported free-21.1 Lua tier (#203).
    if resolve_lua_mailbox.installed():
        connection["lua_bridge"] = resolve_lua_mailbox.status(read_only=True)
    remote = configured_remote_host()
    if remote:
        reason = "Resolve runs on another computer (RESOLVE_SCRIPT_HOST); this reads only the local one."
        return {"summary": reason, "api_used": False,
                **{section: resolve_log.unknown(reason) for section in SECTIONS}, **connection}
    now = time.time() if now is None else now
    facts, pids = process()
    log = resolve_log.read(now)
    folder = os.path.normpath(os.path.expanduser(target)) if target else None
    answer: Dict[str, Any] = {
        "api_used": False,
        "process": facts,
        "log": log,
        "render": render(log, facts.get("running"), folder, now),
        "settings": resolve_prefs.settings(now),
        "library": resolve_prefs.library(now),
        "ports": scripting_ports.report(pids),
    }
    preference = resolve_runtime.scripting_preference()["local"]
    answer["ports"]["preference_set_to_local"] = preference
    return {"summary": _summary(answer), **answer, **connection}
