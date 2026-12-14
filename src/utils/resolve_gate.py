"""One gate in front of the DaVinci Resolve scripting bridge, across threads and processes.

The bridge executes one call at a time, and it is shared by everything on the
machine that talks to Resolve: this server's worker threads, the async
``media_analysis`` tool, the control panel (a separate process), and a second
server instance (stdio and networked servers can share one Resolve). Each of
those used to serialise only against itself, if at all.

``hold(label)`` is the gate:

* In-process, a lock that is re-entrant within a thread and served in arrival
  order, so a short call is not overtaken by a busy neighbour.
* Across processes, an exclusive file lock (``fcntl.flock`` on POSIX,
  ``msvcrt.locking`` on Windows) taken by the outermost holder in this process.

One limit covers both waits: after ``timeout`` seconds ``hold`` raises
``ResolveGateBusy`` naming the call in front, which callers turn into the
structured RESOLVE_BUSY error. The call in front is never interrupted, however
long it runs.

Who is in front is kept in one record, a JSON file next to the lock file -- not
in it, because Windows refuses reads of a locked byte range. Its top level is
the call holding the gate. Its ``long_op`` is the long operation in progress
(``long_resolve_op``), which has its own entry because an older server on the
same machine runs its background jobs without holding the gate. Every entry carries the id of the *call* it belongs
to: a step nested in a call shares that call's entry, and a long operation
started by any other thread or process has to wait for it like everybody else.

The lock lives in the private run folder (``private_state.run_dir``). Earlier
versions kept it in the temp folder, so a holder takes that lock too, after its
own, and keeps the record there as well: an older server on the same machine still
waits, and is waited for. ``RESOLVE_MCP_GATE_LOCK`` moves the lock to one file (the
test suite points it at a private one so it never contends with a real server).
"""
from __future__ import annotations

import errno
import json
import math
import os
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional

from src.utils.private_state import earlier_lock_paths, open_earlier, open_private, run_dir
from src.utils.proc import windows_pid_alive

DEFAULT_TIMEOUT_SECONDS = 30.0
# How long _check() waits for a long operation that does not hold the gate.
DEFAULT_WAIT_SECONDS = 5.0
# A long operation of another process that claims to be older than this is presumed leaked.
MAX_OP_AGE_SECONDS = 2 * 60 * 60
_POLL_SECONDS = 0.05
# How often a call queued in this process looks whether it was cancelled.
_CANCEL_POLL_SECONDS = 0.25
# The record is only ever locked for one read and write.
_RECORD_LOCK_SECONDS = 2.0
# Far past the end of the record: Windows locks are mandatory for the bytes they cover.
_RECORD_LOCK_BYTE = 0x40000000

_turn = threading.Condition()  # guards the in-process state below
_waiters: Deque[object] = deque()  # arrival order
_owner: Optional[int] = None  # thread ident whose turn it is
_held: Optional[Dict[str, Any]] = None  # the owner's entry, once it has the file lock too
_long_op: Optional[Dict[str, Any]] = None  # this process's long operation
_long_op_thread: Optional[int] = None
_lock_fd: Optional[int] = None  # lock-file descriptor, kept open for the process's life
_fd_path: Optional[str] = None
_earlier_held: List[int] = []  # locks of earlier versions taken by the current holder
_blocked_on: Optional[str] = None  # the lock file the owner is waiting for
_record_mutex = threading.Lock()  # this process's threads, around the record's own lock
_meta_fd: Optional[int] = None  # record descriptor, kept open likewise
_meta_fd_path: Optional[str] = None


class ResolveGateBusy(Exception):
    """Another call was in front for longer than this one may wait."""

    def __init__(self, label: str, waited: float, holder: Optional[Dict[str, Any]]):
        self.label = label
        self.waited = waited
        self.holder = holder
        who = (holder or {}).get("label") or "another process"
        pid = (holder or {}).get("pid")
        age = (holder or {}).get("age_seconds")
        super().__init__(
            f"Resolve is busy: {who}" + (f" (pid {pid})" if pid else "")
            + (f", running for {age}s," if age is not None else "")
            + f" held the scripting bridge for the {waited:.0f}s this call waited."
            " This call did not run.")


def lock_path() -> str:
    return os.environ.get("RESOLVE_MCP_GATE_LOCK") or os.path.join(run_dir(), "gate.lock")


def _earlier_paths() -> List[str]:
    """The lock files of versions from before the run folder; none once the lock was moved by hand."""
    return [] if os.environ.get("RESOLVE_MCP_GATE_LOCK") else earlier_lock_paths("davinci_resolve_mcp_gate.lock")


def _meta_path(path: str) -> str:
    return path + ".json"


def default_timeout() -> float:
    raw = os.environ.get("RESOLVE_MCP_GATE_TIMEOUT")
    try:
        limit = float(raw) if raw else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    # "inf" and "nan" are numbers to float(), and neither is a limit.
    return max(0.0, limit) if math.isfinite(limit) else DEFAULT_TIMEOUT_SECONDS


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) is TerminateProcess on Windows, not a probe.
        return windows_pid_alive(pid) is True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _try_lock(fd: int, byte: int = 0) -> bool:
    """Take the lock if it is free. Raises where the disk has no locks at all."""
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, byte, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        return False


def _unlock(fd: int, byte: int = 0) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, byte, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _alive(entry: Any) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("pid"), int) and _pid_alive(entry["pid"])


def _read_record(path: Optional[str] = None) -> Dict[str, Any]:
    """The record beside the lock file (ours by default), {} when absent or unreadable."""
    for _ in range(3):
        try:
            with open(_meta_path(path or lock_path()), "r", encoding="utf-8") as handle:
                record = json.load(handle)
            return record if isinstance(record, dict) else {}
        except ValueError:
            time.sleep(0.01)  # read in the middle of a write
        except OSError:
            break
    return {}


def _foreign_long_op(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Another process's long operation, if the record names one still running.

    This process's own is known from memory; an entry with our pid that memory
    does not know is left over from an earlier process.
    """
    op = record.get("long_op")
    if not _alive(op) or op["pid"] == os.getpid() or not op.get("label"):
        return None
    started = op.get("started_at")
    if not isinstance(started, (int, float)) or time.time() - started > MAX_OP_AGE_SECONDS:
        return None
    return op


def _long_op_elsewhere() -> Optional[Dict[str, Any]]:
    """Another process's long operation, an older server's included."""
    for path in [lock_path(), *_earlier_paths()]:
        op = _foreign_long_op(_read_record(path))
        if op:
            return op
    return None


def _edit_record(edit: Callable[[Dict[str, Any]], None], earlier: bool = True) -> None:
    """Change the record, and the one older servers read, each under its own short lock.

    Best effort. Written in place, ours through a descriptor kept open. The gate
    does not protect it: a background job records itself while another call holds
    the gate.
    """
    global _meta_fd, _meta_fd_path
    with _record_mutex:
        try:
            path = lock_path()
            if _meta_fd is None or _meta_fd_path != path:
                if _meta_fd is not None:
                    os.close(_meta_fd)
                    _meta_fd = None
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                _meta_fd = open_private(_meta_path(path), os.O_RDWR)
                _meta_fd_path = path
            _edit_one_record(_meta_fd, path, edit)
        except OSError:
            pass
        for old in _earlier_paths() if earlier else ():
            fd = open_earlier(_meta_path(old))
            if fd is None:
                continue
            try:
                _edit_one_record(fd, old, edit)
            except OSError:
                pass
            finally:
                os.close(fd)


def _edit_one_record(fd: int, path: str, edit: Callable[[Dict[str, Any]], None]) -> None:
    deadline = time.monotonic() + _RECORD_LOCK_SECONDS
    while not _try_lock(fd, _RECORD_LOCK_BYTE):
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)
    try:
        record = _read_record(path)
        edit(record)
        # Our own long operation is whatever memory says, so a write
        # that was missed earlier is put right here.
        record["long_op"] = _long_op or _foreign_long_op(record)
        data = json.dumps(record).encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
    finally:
        _unlock(fd, _RECORD_LOCK_BYTE)


def _entry(label: str, call: Optional[str] = None) -> Dict[str, Any]:
    return {"call": call or uuid.uuid4().hex, "label": label, "pid": os.getpid(),
            "started_at": time.time()}


def _describe(entry: Dict[str, Any], long_op: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    started = entry.get("started_at")
    age = round(max(0.0, time.time() - started), 1) if isinstance(started, (int, float)) else None
    out = {"label": entry.get("label"), "pid": entry["pid"],
           "same_process": entry["pid"] == os.getpid(), "age_seconds": age}
    if long_op and entry.get("call") and long_op.get("call") == entry["call"]:
        out["operation"] = long_op.get("label")
    return out


def holder() -> Optional[Dict[str, Any]]:
    """Who holds the gate; None when unknown or stale.

    The file's entry is not cleared on release: only a waiter that timed out
    asks, and the process holding the lock at that moment wrote it when it took
    the lock.
    """
    held = _held
    if held is not None:
        return _describe(held, _long_op)
    record = _read_record(_blocked_on)
    return _describe(record, record.get("long_op")) if _alive(record) else None


def held_by_current_thread() -> bool:
    return _owner == threading.get_ident()


def _never_cancelled() -> bool:
    return False


def _take_turn(label: str, start: float, timeout: float, cancelled: Callable[[], bool]) -> None:
    """Queue behind the other threads of this process."""
    global _owner
    ticket = object()
    with _turn:
        _waiters.append(ticket)
        try:
            while _owner is not None or _waiters[0] is not ticket:
                waited = time.monotonic() - start
                if waited >= timeout or cancelled():
                    raise ResolveGateBusy(label, waited, holder())
                _turn.wait(min(timeout - waited, _CANCEL_POLL_SECONDS))
            _owner = threading.get_ident()
        finally:
            _waiters.remove(ticket)
            _turn.notify_all()


def _end_turn() -> None:
    global _owner
    with _turn:
        _owner = None
        _turn.notify_all()


def _acquire_file(label: str, start: float, timeout: float, cancelled: Callable[[], bool]) -> None:
    """Our own lock, then those of earlier versions, always in that order."""
    global _lock_fd, _fd_path
    try:
        path = lock_path()
        if _lock_fd is None or _fd_path != path:
            if _lock_fd is not None:
                os.close(_lock_fd)
                _lock_fd = None
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            _lock_fd, _fd_path = open_private(path, os.O_RDWR), path
        _wait_for_file(_lock_fd, path, label, start, timeout, cancelled)
    except OSError as exc:
        # Going on without it would let two servers drive one Resolve.
        raise OSError(
            exc.errno, f"the lock that keeps servers from driving Resolve at the same time cannot be used "
            f"({exc.strerror}). Set DAVINCI_RESOLVE_MCP_STATE_DIR, the same for every server, to a local "
            "folder you can write to", exc.filename) from exc
    for old in _earlier_paths():
        fd = open_earlier(old)
        if fd is None:
            continue
        _earlier_held.append(fd)
        try:
            if _try_lock(fd):
                continue
        except OSError:
            continue  # no locks on that disk, so no older server holds one there either
        # Whoever queues behind this call reads our record to see why.
        waiting = _entry(f"{label} (waiting for an older version of this server)")
        _edit_record(lambda record: record.update(waiting), earlier=False)
        _wait_for_file(fd, old, label, start, timeout, cancelled)


def _wait_for_file(fd: int, path: str, label: str, start: float, timeout: float,
                   cancelled: Callable[[], bool]) -> None:
    global _blocked_on
    try:
        while not _try_lock(fd):
            _blocked_on = path
            waited = time.monotonic() - start
            if waited >= timeout or cancelled():
                raise ResolveGateBusy(label, waited, holder())
            time.sleep(_POLL_SECONDS)
    finally:
        _blocked_on = None


def _release_file() -> None:
    while _earlier_held:
        fd = _earlier_held.pop()
        _unlock(fd)
        os.close(fd)
    if _lock_fd is not None:
        _unlock(_lock_fd)


@contextmanager
def hold(label: str, timeout: Optional[float] = None,
         cancelled: Callable[[], bool] = _never_cancelled) -> Iterator[None]:
    """Hold the Resolve gate for the duration of the block.

    Re-entrant within a thread. Waits at most ``timeout`` seconds (default
    ``RESOLVE_MCP_GATE_TIMEOUT``, 30 s) for the calls in front, in this process
    and others together, then raises ``ResolveGateBusy``. A waiter whose
    ``cancelled()`` turns true gives up its place the same way, so a call nobody
    waits for any more does not run later.
    """
    global _held
    if held_by_current_thread():
        yield
        return
    start = time.monotonic()
    limit = default_timeout() if timeout is None else timeout
    _take_turn(str(label), start, limit, cancelled)
    try:
        try:
            _acquire_file(str(label), start, limit, cancelled)
            if cancelled():
                raise ResolveGateBusy(str(label), time.monotonic() - start, None)
            entry = _held = _entry(str(label))
            _edit_record(lambda record: record.update(entry))
            yield
        finally:
            _held = None
            _release_file()
    finally:
        _end_turn()


def current_long_op() -> Optional[Dict[str, Any]]:
    """The long operation in progress, in this process or another, or None."""
    op = _long_op or _long_op_elsewhere()
    return {**_describe(op), "started_at": op["started_at"]} if op else None


@contextmanager
def long_resolve_op(label: str, timeout: Optional[float] = None) -> Iterator[None]:
    """Record a long synchronous Resolve call for its duration.

    One at a time on the machine. Inside one of its own, a thread just goes on.
    Any other caller waits, then gets ``ResolveGateBusy``: for at most
    ``DEFAULT_WAIT_SECONDS`` when it holds the gate, because others queue behind
    it, and for the gate's own limit otherwise.
    """
    global _long_op, _long_op_thread
    ident = threading.get_ident()
    if _long_op_thread == ident:
        yield
        return
    held = _held if held_by_current_thread() else None
    if timeout is None:
        timeout = DEFAULT_WAIT_SECONDS if held else default_timeout()
    entry = _entry(str(label), held and held["call"])
    start = time.monotonic()
    while True:
        with _turn:
            mine = _long_op is None and _long_op_elsewhere() is None
            if mine:
                _long_op, _long_op_thread = entry, ident
        if mine:
            in_front: Dict[str, Any] = {}

            def claim(record: Dict[str, Any]) -> None:
                global _long_op, _long_op_thread
                theirs = _foreign_long_op(record)
                if theirs:
                    in_front.update(theirs)
                    _long_op = _long_op_thread = None
            _edit_record(claim)
            if not in_front:
                break
            _edit_record(lambda record: None)  # take back what one of the records already says
        waited = time.monotonic() - start
        if waited >= timeout:
            raise ResolveGateBusy(str(label), waited, current_long_op())
        time.sleep(_POLL_SECONDS)
    try:
        yield
    finally:
        _long_op = _long_op_thread = None
        _edit_record(lambda record: None)


def wait_until_free(timeout_seconds: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Wait briefly for another caller's long operation to finish.

    Returns None when there is none (or it ends within the timeout), otherwise
    the still-running operation. The thread running the current long operation
    never waits for itself. The default is DEFAULT_WAIT_SECONDS, read at call
    time.
    """
    if _long_op_thread == threading.get_ident():
        return None
    limit = DEFAULT_WAIT_SECONDS if timeout_seconds is None else max(0.0, float(timeout_seconds))
    deadline = time.monotonic() + limit
    while True:
        op = current_long_op()
        if op is None or time.monotonic() >= deadline:
            return op
        time.sleep(_POLL_SECONDS)


class GateLock:
    """A ``with``-able handle on the gate, for code that holds a lock object."""

    def __init__(self, label: str):
        self.label = label
        self._stack = threading.local()

    def __enter__(self):
        cm = hold(self.label)
        cm.__enter__()
        stack = getattr(self._stack, "items", None)
        if stack is None:
            stack = self._stack.items = []
        stack.append(cm)
        return self

    def __exit__(self, *exc):
        return self._stack.items.pop().__exit__(*exc)
