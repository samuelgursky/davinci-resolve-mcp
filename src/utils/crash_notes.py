"""Which calls Resolve crashed in, from the crash reports macOS keeps.

A crash report says when Resolve crashed and which build it was. The change
journal says which change was in progress at that moment. Put together they are
one line in ``crash-notes.jsonl``, next to the journal. After two crashes of the
same call on the same build, that call is refused on that build.

Only changes are journaled, so a crash in a read, or while nothing was being
changed, is noted without a call and never blocks anything. Windows and Linux
crash files are not read: their format is not documented in this repository.

``RESOLVE_MCP_CRASH_REPORTS_DIR`` names another folder of reports (the test
suite uses it). ``RESOLVE_MCP_ALLOW_CRASHING_CALLS``, a comma-separated list of
calls, lets the operator allow calls this module refuses.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils import change_journal
from src.utils.private_state import open_private_log

logger = logging.getLogger("resolve-mcp.crash-notes")

ALLOW_ENV = "RESOLVE_MCP_ALLOW_CRASHING_CALLS"
CRASHES_BEFORE_REFUSAL = 2
#: A Resolve that crashes while it quits has quit; refusing would leave no way to close it.
_NEVER_REFUSED = frozenset({"resolve_control.quit", "granular.quit_app", "granular.quit_resolve"})
#: A call that failed may have returned just before the report's capture time.
_RETURNED_SECONDS = 5.0
#: How long the open entry of an ended process still counts as in progress.
_OPEN_SECONDS = 60 * 60
#: A report that cannot be read yet is tried again while it is this new.
_STILL_WRITING_SECONDS = 10 * 60
_MAX_REPORT_BYTES = 64 * 1024 * 1024
_REPORTED = 20

_live_build: Callable[[], Optional[str]] = lambda: None
_scanned: Optional[Tuple[str, int]] = None  # (folder, its mtime) of the last complete scan
_notes_seen: Tuple[str, int, List[Dict[str, Any]]] = ("", -1, [])


def register_live_build(fn: Callable[[], Optional[str]]) -> None:
    """``fn()`` asks the running Resolve for its build. Called only for a call that has crashed twice."""
    global _live_build
    _live_build = fn


def reports_dir() -> Optional[str]:
    override = os.environ.get("RESOLVE_MCP_CRASH_REPORTS_DIR")
    if override:
        return override
    if sys.platform != "darwin":
        return None
    return os.path.join(os.path.expanduser("~"), "Library", "Logs", "DiagnosticReports")


def _notes_path() -> str:
    return os.path.join(change_journal.journal_dir(), "crash-notes.jsonl")


def notes() -> List[Dict[str, Any]]:
    """One note per crash report, oldest crash first."""
    global _notes_seen
    path = _notes_path()
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    if _notes_seen[:2] != (path, size):
        by_report: Dict[str, Dict[str, Any]] = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        note = json.loads(line)
                        # Two servers may have noted the same report.
                        by_report.setdefault(note["report"], {
                            "report": note["report"], "at": float(note["at"]),
                            "build": note.get("build"), "operation": note.get("operation")})
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            return []
        _notes_seen = (path, size, sorted(by_report.values(), key=lambda note: note["at"]))
    return _notes_seen[2]


def _read_report(path: str) -> Optional[Dict[str, Any]]:
    """{"at", "version", "bundle_version"} of a Resolve crash, {} for another report, None if unreadable."""
    try:
        if os.path.getsize(path) > _MAX_REPORT_BYTES:
            return {}
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            header = json.loads(handle.readline())
            if str(header.get("bug_type")) != "309":
                return {}  # a hang or a resource report, not a crash
            body = json.loads(handle.read())
        bundle = body.get("bundleInfo") or {}
        identifier = str(bundle.get("CFBundleIdentifier") or header.get("bundleID") or "")
        if not identifier.startswith("com.blackmagic-design.DaVinciResolve"):
            return {}
        at = datetime.strptime(body["captureTime"], "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
        return {"at": at, "version": str(bundle.get("CFBundleShortVersionString") or ""),
                "bundle_version": str(bundle.get("CFBundleVersion") or "")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _build_from_report(report: Dict[str, Any]) -> Optional[str]:
    """The report's build in the API's spelling, when the two numbers fit together.

    The bundle of API version 19.1.3.7 says 19.1.3 and 19.1.30007.
    """
    short, long = report["version"].split("."), report["bundle_version"].split(".")
    if len(short) == 3 and len(long) == 3 and short[:2] == long[:2] and all(p.isdigit() for p in short + long):
        patch, build = divmod(int(long[2]), 10000)
        if patch == int(short[2]):
            return f"{report['version']}.{build}"
    return None


def _in_progress(at: float, journal: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The change Resolve was in at that moment: the one that started last."""
    def covers(entry: Dict[str, Any]) -> bool:
        if entry["started"] > at:
            return False
        if entry["ended"] is None or entry["outcome"] == "repeated":
            return not entry["process_ended"] or at - entry["started"] <= _OPEN_SECONDS
        return at <= entry["ended"] + (0.0 if entry["outcome"] == "done" else _RETURNED_SECONDS)
    return max(filter(covers, journal), key=lambda entry: entry["started"], default=None)


def refresh() -> None:
    """Note the crash reports that are new since last time. One stat when there are none."""
    global _scanned
    folder = reports_dir()
    if folder is None:
        return
    try:
        state = (folder, os.stat(folder).st_mtime_ns)
        if state == _scanned:
            return
        known = {note["report"] for note in notes()}
        fresh = [name for name in os.listdir(folder)
                 if name.startswith("Resolve") and name.endswith(".ips") and name not in known]
        complete, journal = True, None
        for name in sorted(fresh):
            path = os.path.join(folder, name)
            report = _read_report(path)
            if report is None and time.time() - os.path.getmtime(path) < _STILL_WRITING_SECONDS:
                complete = False  # finishing it does not touch the folder's time
            if not report:
                continue
            if journal is None:
                journal = change_journal.entries()
            entry = _in_progress(report["at"], journal)
            build = _build_from_report(report)
            # The journal's spelling is the one the refusal compares with.
            if entry and entry["build"] and str(entry["build"]).startswith(report["version"] + "."):
                build = entry["build"]
            os.makedirs(change_journal.journal_dir(), mode=0o700, exist_ok=True)
            with open_private_log(_notes_path()) as handle:
                handle.write(json.dumps({"report": name, "at": report["at"], "build": build,
                                         "operation": entry and entry["operation"]}) + "\n")
        if complete:
            _scanned = state
    except OSError as exc:
        logger.debug("crash reports not read: %s", exc)


def _allowed_by_operator(operation: str) -> bool:
    return operation in {name.strip() for name in os.environ.get(ALLOW_ENV, "").split(",")}


def refusal(operation: str, params: Any = None, *, override_param: bool = True) -> Optional[Dict[str, Any]]:
    """The answer to give instead of running a call that keeps crashing this build, or None."""
    if operation in _NEVER_REFUSED:
        return None
    try:
        refresh()
        crashes = [note for note in notes() if note["operation"] == operation and note["build"]]
        if len(crashes) < CRASHES_BEFORE_REFUSAL:
            return None
        if _allowed_by_operator(operation) or (
                override_param and isinstance(params, dict) and params.get("allow_risky_operation") is True):
            return None
        build = _live_build()
    except Exception as exc:  # this check must never break the call it guards
        logger.warning("crash notes not checked: %s", exc)
        return None
    crashes = [note for note in crashes if note["build"] == build]
    if len(crashes) < CRASHES_BEFORE_REFUSAL:
        return None
    last = crashes[-1]
    how = f"start the server with {ALLOW_ENV}={operation}"
    if override_param:
        how = f"pass allow_risky_operation=true on this call, or {how}"
    return {
        "success": False,
        "error": {
            "message": (f"'{operation}' was not run: Resolve {build} crashed {len(crashes)} times while this "
                        f"call was running, last on {change_journal._iso(last['at'])}."),
            "code": "CRASHED_BEFORE",
            "category": "destructive_blocked",
            "retryable": False,
            "remediation": (f"Do it another way or in Resolve itself. To run it all the same, save the project "
                            f"first and {how}. Another Resolve build is not affected."),
            "state": {"crashes": len(crashes), "resolve_build": build,
                      "last_crash_age_seconds": change_journal._age(last["at"]), "report": last["report"]},
        },
    }


def status() -> Dict[str, Any]:
    """The crashes on record, newest first, and the calls refused because of them."""
    refresh()
    all_notes = notes()
    counts: Dict[Tuple[str, str], int] = {}
    for note in all_notes:
        if note["operation"] and note["build"]:
            key = (note["operation"], note["build"])
            counts[key] = counts.get(key, 0) + 1
    return {
        "reports_read": reports_dir() is not None,
        "crash_count": len(all_notes),
        "crashes": [
            {"at": change_journal._iso(note["at"]), "age_seconds": change_journal._age(note["at"]),
             "resolve_build": note["build"], "during": note["operation"], "report": note["report"]}
            for note in reversed(all_notes[-_REPORTED:])],
        "refused_calls": [
            {"operation": operation, "resolve_build": build, "crashes": count}
            for (operation, build), count in sorted(counts.items())
            if count >= CRASHES_BEFORE_REFUSAL and operation not in _NEVER_REFUSED
            and not _allowed_by_operator(operation)],
    }
