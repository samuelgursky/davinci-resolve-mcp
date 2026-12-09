"""One gate in front of the DaVinci Resolve scripting bridge, across threads and processes.

The bridge executes one call at a time, and it is shared by everything on the
machine that talks to Resolve: this server's worker threads, the async
``media_analysis`` tool, the control panel (a separate process), and a second
server instance (stdio and networked servers can share one Resolve). Each of
those used to serialise only against itself, if at all.

``hold(label)`` is the gate:

* In-process, a re-entrant lock. Waiting on it blocks, as the old per-server
  bridge lock did: a serial client's own calls queue.
* Across processes, an exclusive file lock (``fcntl.flock`` on POSIX,
  ``msvcrt.locking`` on Windows) taken by the outermost holder in this process.
  Waiting on another process is bounded: after ``timeout`` seconds ``hold``
  raises ``ResolveGateBusy`` naming the holder, which callers turn into the
  structured RESOLVE_BUSY error.

Holder metadata (label, pid, started_at) is written to a sidecar JSON next to
the lock file -- not into it, because Windows refuses reads of a locked byte
range. ``resolve_busy`` remains the named, advisory record of a *long* operation;
``holder()`` is the gate's own read side, used when no long op is registered.

The lock path defaults to the temp dir and can be moved with
``RESOLVE_MCP_GATE_LOCK`` (the test suite points it at a private file so it never
contends with a real server on the same machine).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from src.utils.proc import windows_pid_alive

DEFAULT_TIMEOUT_SECONDS = 30.0
_POLL_SECONDS = 0.05

_RLOCK = threading.RLock()
_owner: Optional[int] = None  # thread ident holding _RLOCK
_depth = 0  # re-entry depth of the owner; touched only while holding _RLOCK
_lock_fd: Optional[int] = None  # lock-file descriptor, kept open for the process's life
_fd_path: Optional[str] = None
_meta_fd: Optional[int] = None  # holder-record descriptor, kept open likewise
_meta_fd_path: Optional[str] = None


class ResolveGateBusy(Exception):
    """Another process held the gate past the timeout."""

    def __init__(self, label: str, waited: float, holder: Optional[Dict[str, Any]]):
        self.label = label
        self.waited = waited
        self.holder = holder
        who = (holder or {}).get("label") or "another process"
        pid = (holder or {}).get("pid")
        super().__init__(
            f"Resolve is busy: {who}" + (f" (pid {pid})" if pid else "")
            + f" held the scripting bridge for the {waited:.0f}s this call waited.")


def lock_path() -> str:
    return os.environ.get("RESOLVE_MCP_GATE_LOCK") or os.path.join(
        tempfile.gettempdir(), "davinci_resolve_mcp_gate.lock")


def _meta_path(path: str) -> str:
    return path + ".json"


def default_timeout() -> float:
    raw = os.environ.get("RESOLVE_MCP_GATE_TIMEOUT")
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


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


def _try_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _write_meta(path: str, label: str) -> None:
    """Overwrite the holder record in place, through a descriptor kept open.

    Never cleared on release: only a waiter that timed out reads it, and the
    process holding the lock at that moment wrote it when it took the lock.
    """
    global _meta_fd, _meta_fd_path
    try:
        if _meta_fd is None or _meta_fd_path != path:
            if _meta_fd is not None:
                os.close(_meta_fd)
            _meta_fd = os.open(_meta_path(path), os.O_RDWR | os.O_CREAT, 0o666)
            _meta_fd_path = path
        data = json.dumps({"label": label, "pid": os.getpid(), "started_at": time.time()}).encode("utf-8")
        os.lseek(_meta_fd, 0, os.SEEK_SET)
        os.ftruncate(_meta_fd, 0)
        os.write(_meta_fd, data)
    except OSError:
        pass


def holder() -> Optional[Dict[str, Any]]:
    """Who holds the gate, from its sidecar; None when unknown or stale."""
    try:
        with open(_meta_path(lock_path()), "r", encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    pid = record.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return None
    started = record.get("started_at")
    age = round(max(0.0, time.time() - started), 1) if isinstance(started, (int, float)) else None
    return {"label": record.get("label"), "pid": pid,
            "same_process": pid == os.getpid(), "age_seconds": age}


def held_by_current_thread() -> bool:
    return _owner == threading.get_ident()


def _acquire_file(label: str, timeout: float) -> None:
    global _lock_fd, _fd_path
    path = lock_path()
    if _lock_fd is None or _fd_path != path:
        if _lock_fd is not None:
            os.close(_lock_fd)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        _lock_fd, _fd_path = os.open(path, os.O_RDWR | os.O_CREAT, 0o666), path
    start = time.monotonic()
    while not _try_lock(_lock_fd):
        waited = time.monotonic() - start
        if waited >= timeout:
            raise ResolveGateBusy(label, waited, holder())
        time.sleep(_POLL_SECONDS)
    _write_meta(path, label)


def _release_file() -> None:
    if _lock_fd is not None:
        _unlock(_lock_fd)


@contextmanager
def hold(label: str, timeout: Optional[float] = None) -> Iterator[None]:
    """Hold the Resolve gate for the duration of the block.

    Re-entrant within a thread. Blocks on other threads of this process; waits at
    most ``timeout`` seconds (default ``RESOLVE_MCP_GATE_TIMEOUT``, 30 s) on
    another process, then raises ``ResolveGateBusy``.
    """
    global _owner, _depth
    _RLOCK.acquire()
    try:
        if _depth == 0:
            _acquire_file(str(label), default_timeout() if timeout is None else timeout)
        _owner = threading.get_ident()
        _depth += 1
    except BaseException:
        _RLOCK.release()
        raise
    try:
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            _owner = None
            _release_file()
        _RLOCK.release()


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
