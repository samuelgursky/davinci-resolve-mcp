"""What this server is changing in Resolve right now, written down before it starts.

Every changing call gets one line when it starts and one when it ends, in a file
of this process's own in the private state folder. A process that is killed, or
a machine that stops, leaves the first line without the second: that is how the
next server knows a change was cut off half way.

A line carries the call's name, the project and timeline ids, a hash of its
parameters, the Resolve build and the time. Never a parameter's value: values
hold names, text and paths.

Nothing here calls Resolve or stops an edit. Ids and build are the ones the
server had read anyway, and are None when it had not. A journal that cannot be
written is logged once, shown in ``status()``, and the edit goes on.

``RESOLVE_MCP_CHANGE_JOURNAL_DIR`` moves the folder (the test suite uses it).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils import operation_result
from src.utils.private_state import open_private_log, private_state_dir
from src.utils.resolve_gate import _pid_alive

logger = logging.getLogger("resolve-mcp.change-journal")

#: A process starts its next file beyond this size.
MAX_FILE_BYTES = 1_000_000
#: Files of ended processes are deleted after this, or beyond this many.
MAX_AGE_SECONDS = 14 * 24 * 60 * 60
MAX_FILES = 60
#: An entry open longer than this is reported although its process id is in use:
#: ids are reused, and a hung call is worth reporting too.
LONG_OPEN_SECONDS = 2 * 60 * 60
_REPORTED = 20

#: Parameters that say how a call is made, not what it changes.
_CONTROL_PARAMS = frozenset({
    "allow_risky_operation", "acknowledge_trap", "confirm_token", "confirmToken",
    "analysis_run_id", "analysisRunId", "dry_run", "dryRun",
})

_PREFIX, _SUFFIX = "changes-", ".jsonl"
_lock = threading.Lock()  # around the three below
_session = ""
_session_pid = 0
_file_number = 0
_problem: Optional[str] = None
_ended_files: Dict[str, Tuple[int, List[Dict[str, Any]]]] = {}  # path -> (size, entries)
_build_reader: Callable[[], Optional[str]] = lambda: None
_current: ContextVar[Optional["_Change"]] = ContextVar("resolve_mcp_change", default=None)


def register_build_reader(fn: Callable[[], Optional[str]]) -> None:
    """``fn()`` names the connected Resolve build without calling Resolve, or None."""
    global _build_reader
    _build_reader = fn


def journal_dir() -> str:
    return os.environ.get("RESOLVE_MCP_CHANGE_JOURNAL_DIR") or os.path.join(
        private_state_dir(), "change-journal")


def params_hash(params: Any) -> str:
    """Equal for two calls that ask for the same change; says nothing else about them."""
    if isinstance(params, dict):
        # dict.items: the server's params record which keys the action read, and this is not a read.
        params = {str(k): v for k, v in dict.items(params) if str(k) not in _CONTROL_PARAMS}
    text = json.dumps(params or {}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _note_problem(exc: BaseException) -> None:
    global _problem
    if _problem is None:
        logger.warning("changes are not being written down (%s: %s); edits go on without it",
                       type(exc).__name__, exc)
    _problem = f"{type(exc).__name__}: {exc}"


def _append(path: str, event: Dict[str, Any]) -> None:
    # Opened per line: an open handle would keep the folder from being deleted on Windows.
    with open_private_log(path) as handle:
        handle.write(json.dumps(event) + "\n")


def _own_file() -> str:
    global _session, _session_pid, _file_number
    folder = journal_dir()
    with _lock:
        if _session_pid != os.getpid():
            _session, _session_pid, _file_number = uuid.uuid4().hex[:8], os.getpid(), 0
            _prune(folder)
        while True:
            path = os.path.join(folder, f"{_PREFIX}{_session_pid}-{_session}-{_file_number}{_SUFFIX}")
            try:
                if os.path.getsize(path) < MAX_FILE_BYTES:
                    return path
            except OSError:
                os.makedirs(folder, mode=0o700, exist_ok=True)
                return path
            _file_number += 1


def _files(folder: str) -> List[Tuple[str, int, bool, int, float]]:
    """[(path, pid, written by this process, size, modified)] of the journal files."""
    found = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                parts = entry.name[len(_PREFIX):-len(_SUFFIX)].split("-")
                if (not entry.name.startswith(_PREFIX) or not entry.name.endswith(_SUFFIX)
                        or len(parts) != 3 or not parts[0].isdigit()):
                    continue
                stat = os.stat(entry.path)  # Windows keeps an old size in entry.stat()
                mine = int(parts[0]) == os.getpid() and parts[1] == _session
                found.append((entry.path, int(parts[0]), mine, stat.st_size, stat.st_mtime))
    except OSError:
        pass
    return found


def _process_ended(pid: int, mine: bool) -> bool:
    # Our own id on a file we did not write: an earlier process had it.
    return not mine and (pid == os.getpid() or not _pid_alive(pid))


def _prune(folder: str) -> None:
    newest_first = sorted(_files(folder), key=lambda f: f[4], reverse=True)
    for position, (path, pid, mine, _size, modified) in enumerate(newest_first):
        old = time.time() - modified > MAX_AGE_SECONDS
        if (old or position >= MAX_FILES) and _process_ended(pid, mine):
            try:
                os.remove(path)
            except OSError:
                pass


def _read(path: str) -> List[Dict[str, Any]]:
    """The entries of one file, each with its ``ended`` and ``outcome`` (None while open)."""
    entries: Dict[str, Dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                    if event["event"] == "start":
                        entries[event["id"]] = {
                            "id": event["id"], "operation": str(event["operation"]),
                            "params": event["params"], "started": float(event["at"]),
                            "project_id": event.get("project_id"),
                            "timeline_id": event.get("timeline_id"),
                            "build": event.get("build"), "ended": None, "outcome": None, "file": path}
                    elif event["id"] in entries:
                        entries[event["id"]].update(ended=float(event["at"]), outcome=event["outcome"])
                except (ValueError, KeyError, TypeError):
                    continue  # a line cut off when the process was killed
    except OSError:
        pass
    return list(entries.values())


def entries() -> List[Dict[str, Any]]:
    """Every entry on disk, oldest first, with ``process_ended``."""
    out = []
    for path, pid, mine, _size, _modified in _files(journal_dir()):
        ended = _process_ended(pid, mine)
        out += [{**entry, "process_ended": ended, "own": mine} for entry in _read(path)]
    return sorted(out, key=lambda entry: entry["started"])


def _left_open() -> List[Dict[str, Any]]:
    """Entries ended processes left open. Cheap: such a file is read once."""
    out: List[Dict[str, Any]] = []
    for path, pid, mine, size, _modified in _files(journal_dir()):
        known = _ended_files.get(path)
        if known is None or known[0] != size:
            if not _process_ended(pid, mine):
                continue
            known = _ended_files[path] = (size, [e for e in _read(path) if e["ended"] is None])
        out += known[1]
    return out


def _agrees(one: Optional[str], other: Optional[str]) -> bool:
    return one is None or other is None or one == other


class _Change:
    """One changing call. Nothing is written until ``start``: it may still be refused."""

    def __init__(self, operation: str, params: Any):
        self.operation, self.params = operation, params
        self.project_id: Optional[str] = None
        self.timeline_id: Optional[str] = None
        self.id: Optional[str] = None
        self.path: Optional[str] = None
        self.repeats: List[Dict[str, Any]] = []
        self.unknown_calls: Dict[str, Dict[str, Any]] = {}  # call -> what is known about it

    def start(self) -> None:
        if self.id is not None:
            return
        self.id = uuid.uuid4().hex[:12]
        try:
            fingerprint = params_hash(self.params)
            self.repeats = [
                entry for entry in _left_open()
                if entry["operation"] == self.operation and entry["params"] == fingerprint
                and _agrees(entry["project_id"], self.project_id)
                and _agrees(entry["timeline_id"], self.timeline_id)]
            path = _own_file()
            _append(path, {
                "event": "start", "id": self.id, "at": time.time(), "operation": self.operation,
                "project_id": self.project_id, "timeline_id": self.timeline_id,
                "params": fingerprint, "build": _build_reader()})
            self.path = path
        except Exception as exc:
            _note_problem(exc)

    def end(self, outcome: str) -> None:
        if self.path is None:
            return
        if self.unknown_calls:
            outcome = "unknown"
        try:
            _append(self.path, {"event": "end", "id": self.id, "at": time.time(), "outcome": outcome})
            if outcome == "done":
                for entry in self.repeats:
                    with open_private_log(entry["file"]) as handle:
                        # The blank line: the file may end in half a line.
                        handle.write("\n" + json.dumps({"event": "end", "id": entry["id"],
                                                        "at": time.time(), "outcome": "repeated"}) + "\n")
        except Exception as exc:
            _note_problem(exc)

    def warn(self, result: Any) -> Any:
        """The answer, saying so when part of it, or an earlier try at it, has no known outcome."""
        if self.unknown_calls:
            result = self._with_warning(result, (
                f"{', '.join(self.unknown_calls)} was sent to Resolve and never answered, so it may have been "
                "made. Read the project before doing it again."))
            error = result.get("error") if isinstance(result, dict) else None
            if isinstance(error, dict):  # a plain failure would invite a second try
                error.update(code="OUTCOME_UNKNOWN", category="timeout", retryable=False)
                for details in self.unknown_calls.values():
                    if details:
                        error["state"] = {**details, **(error.get("state") or {})}
        if not self.repeats:
            return result
        last = max(self.repeats, key=lambda entry: entry["started"])
        text = (f"This same change ({self.operation}) was started {_iso(last['started'])} "
                f"({_age(last['started'])}s ago) by a server that ended before it finished, so it may "
                "already have been made, fully or in part. Check the result for a double edit.")
        if last["timeline_id"] is None:
            text += " Which timeline that was is not recorded."
        return self._with_warning(result, text)

    @staticmethod
    def _with_warning(result: Any, text: str) -> Any:
        if isinstance(result, dict):
            given = result.get("warnings")
            result["warnings"] = (list(given) if isinstance(given, (list, tuple))
                                  else [given] if given else []) + [text]
        elif isinstance(result, str):
            result = f"{result}\n{text}"
        else:
            logger.warning(text)
        return result


def _outcome(result: Any) -> str:
    return "done" if operation_result.normalize_status(result) in ("success", "partial") else "failed"


def run(operation: str, params: Any, call: Callable[[], Any], *, start: bool = False) -> Any:
    """Run one changing call; what it starts is closed when it returns or raises.

    The entry is written when ``start_change()`` is reached inside, or at once
    with ``start``. Outcomes: ``done``; ``failed``, the answer says it did not
    work or asks for confirmation; ``unknown``, it raised, or Resolve never answered one
    of its calls.
    """
    change = _Change(operation, params)
    token = _current.set(change)
    outcome = "unknown"
    try:
        if start:
            change.start()
        result = call()
        try:
            outcome = _outcome(result)
        except Exception:
            pass
    finally:
        _current.reset(token)
        change.end(outcome)
    return change.warn(result)


def note_project(project_id: Any) -> None:
    """The project the current change is in, from code that has just read it."""
    change = _current.get()
    if change is not None and project_id:
        change.project_id = str(project_id)


def note_unknown(call: str, details: Dict[str, Any]) -> None:
    """A call of the current change was sent and has no answer: the change ends ``unknown``."""
    change = _current.get()
    if change is not None:
        change.unknown_calls.setdefault(call, details)


def start_change(timeline_id: Optional[str] = None) -> None:
    """The current call is about to change something. A second time does nothing."""
    change = _current.get()
    if change is not None and change.id is None:
        change.timeline_id = timeline_id
        change.start()


def carry(fn: Callable[[], Any]) -> Callable[[], Any]:
    """``fn`` for another thread, with an entry of its own for the current change.

    The call that starts a background job is over long before the job is.
    """
    change = _current.get()
    if change is None:
        return fn

    def in_other_thread() -> Any:
        again = _Change(change.operation, change.params)
        again.project_id, again.timeline_id = change.project_id, change.timeline_id
        token = _current.set(again)
        outcome = "unknown"
        try:
            again.start()
            result = fn()
            outcome = _outcome(result)
            return result
        finally:
            _current.reset(token)
            again.end(outcome)
    return in_other_thread


def _iso(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _age(at: float) -> int:
    return max(0, int(time.time() - at))


def status() -> Dict[str, Any]:
    """Changes that were started and never finished, newest first."""
    unfinished = [
        entry for entry in reversed(entries())
        if entry["ended"] is None and not entry["own"]
        and (entry["process_ended"] or _age(entry["started"]) > LONG_OPEN_SECONDS)]
    out: Dict[str, Any] = {
        "unfinished_count": len(unfinished),
        "unfinished": [
            {"operation": entry["operation"], "started_at": _iso(entry["started"]),
             "age_seconds": _age(entry["started"]), "project_id": entry["project_id"],
             "timeline_id": entry["timeline_id"], "resolve_build": entry["build"],
             "process_ended": entry["process_ended"]}
            for entry in unfinished[:_REPORTED]],
    }
    if unfinished:
        out["note"] = ("These changes were started and their end was never recorded. Each may have been "
                       "made, fully or in part. Look at the timeline before making one again.")
    if _problem:
        out["problem"] = f"changes are not being written down: {_problem}"
    return out
