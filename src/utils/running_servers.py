"""Which servers of this user are running on this machine, and at which version.

Each server and control panel keeps one small file in the private run folder and
holds a lock on it for as long as it lives. The lock, not the process id, says it
is running: ids are reused, and a crash releases the lock by itself.

The same file carries what the other servers have to know about it: the timelines
its clients have locked (src/utils/timeline_locks.py).

Versions from before the run folder write no such file. They are looked for in
the process table instead, which is slow enough to leave to a diagnosis and to
the one look a server takes when it starts.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Set

from src.utils.private_state import open_private, run_dir
from src.utils.resolve_gate import _RECORD_LOCK_BYTE, _try_lock, _unlock

logger = logging.getLogger("resolve-mcp.running-servers")

_mutex = threading.RLock()
_own: Dict[str, Any] = {}  # path, fd and record of this process's file
_CLAIM_SECONDS = 2.0
_SERVER_SCRIPT = re.compile(r"src[\\/]server\.py(?=[\"'\s]|$)")
_PANEL = re.compile(r"-m\s+src\.control_panel(?=\s|$)|src[\\/]analysis_dashboard\.py(?=[\"'\s]|$)")


def _folder() -> str:
    path = os.path.join(run_dir(), "servers")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _write() -> None:
    data = json.dumps(_own["record"]).encode("utf-8")
    os.lseek(_own["fd"], 0, os.SEEK_SET)
    os.write(_own["fd"], data)
    os.ftruncate(_own["fd"], len(data))


def announce(version: Optional[str] = None, kind: str = "server") -> None:
    """Put this process on the list until it ends. Raises OSError when it cannot."""
    with _mutex:
        if _own.get("pid") == os.getpid():
            return
        _running(prune=True)
        for _ in range(5):
            path = os.path.join(_folder(), f"{os.getpid()}-{uuid.uuid4().hex[:8]}.json")
            fd = open_private(path, os.O_RDWR)
            deadline = time.monotonic() + _CLAIM_SECONDS
            # Another server that tidies up may be looking at the new file just now,
            # and may have removed it.
            while not _try_lock(fd, _RECORD_LOCK_BYTE) and time.monotonic() < deadline:
                time.sleep(0.01)
            if os.path.exists(path):
                break
            os.close(fd)
        else:
            raise OSError("could not add this server to the list of running servers")
        _own.update(pid=os.getpid(), path=path, fd=fd, record={
            "pid": os.getpid(), "parent": os.getppid(), "kind": kind, "version": version,
            "started_at": time.time(),
            "location": os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        })
        _write()
        atexit.register(withdraw)


def withdraw() -> None:
    """Take this process off the list."""
    with _mutex:
        if _own.get("pid") != os.getpid():
            return
        _unlock(_own["fd"], _RECORD_LOCK_BYTE)
        os.close(_own["fd"])
        try:
            os.remove(_own["path"])
        except OSError:
            pass
        _own.clear()
        atexit.unregister(withdraw)


def publish(**fields: Any) -> None:
    """Change what this process's entry tells the other servers."""
    with _mutex:
        announce()
        _own["record"].update(fields)
        _write()


def _read(path: str) -> Optional[Dict[str, Any]]:
    for _ in range(3):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
            return record if isinstance(record, dict) and isinstance(record.get("pid"), int) else None
        except ValueError:
            time.sleep(0.01)  # read in the middle of a write
        except OSError:
            break
    return None


def _running(prune: bool = False) -> List[Dict[str, Any]]:
    """The entries of the other running servers; ``prune`` removes those of ended ones."""
    found = []
    folder = _folder()
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not name.endswith(".json") or path == _own.get("path"):
            continue
        try:
            fd = open_private(path, os.O_RDWR)
        except OSError:
            continue
        try:
            ended = _try_lock(fd, _RECORD_LOCK_BYTE)
            if ended and prune and os.name != "nt":
                os.remove(path)
        except OSError:
            ended = True
        finally:
            os.close(fd)  # releases the lock too
        if ended:
            if prune and os.name == "nt":  # an open file cannot be removed there
                try:
                    os.remove(path)
                except OSError:
                    pass
            continue
        record = _read(path)
        if record:
            found.append(record)
    return found


def others() -> List[Dict[str, Any]]:
    """The entries of the other running servers; none when the folder cannot be read."""
    with _mutex:
        try:
            return _running()
        except OSError as exc:
            logger.debug("cannot read the list of running servers: %s", exc)
            return []


@contextmanager
def exclusive(name: str) -> Iterator[None]:
    """Hold a short lock shared by every running server, for one look and one write."""
    fd = open_private(os.path.join(run_dir(), name), os.O_RDWR)
    try:
        deadline = time.monotonic() + _CLAIM_SECONDS
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError("another server is changing the same list; try again")
            time.sleep(0.01)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _script_path(args: str, end: int) -> Optional[str]:
    """The existing absolute path that ends at ``end``. ps does not quote, so a space proves nothing."""
    for start in [0, *(m.end() for m in re.finditer(r"[\s\"']", args[:end]))]:
        path = args[start:end]
        if os.path.isabs(path) and os.path.isfile(path):
            return path
    return None


def _version_on_disk(server_file: str) -> Optional[str]:
    try:
        with open(server_file, "r", encoding="utf-8", errors="replace") as handle:
            found = re.search(r'^VERSION = "([^"]+)"', handle.read(4096), re.M)
        return found.group(1) if found else None
    except OSError:
        return None


def installed_version() -> Optional[str]:
    """The version of the checkout this process was started from."""
    return _version_on_disk(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py"))


def without_entry(known: Set[int]) -> Optional[List[Dict[str, Any]]]:
    """Servers in the process table that are not on the list; None when it cannot be read."""
    from src.utils import resolve_runtime

    table = resolve_runtime._process_table()
    if table is None:
        return None
    candidates = [
        row for row in table
        if row["pid"] not in known and "python" in ((row.get("args") or "") + (row.get("comm") or "")).lower()
        and (_SERVER_SCRIPT.search(row.get("args") or "") or _PANEL.search(row.get("args") or ""))]
    found = []
    # The table names every user's processes; another user's servers drive their own Resolve.
    for row in resolve_runtime._our_rows(candidates) if candidates else ():
        args = row["args"]
        script = _SERVER_SCRIPT.search(args)
        path = _script_path(args, script.end()) if script else None
        # Other projects have a src/server.py too.
        if path and os.path.isfile(os.path.join(os.path.dirname(path), "utils", "resolve_connection.py")):
            found.append({"pid": row["pid"], "kind": "server", "version": None,
                          "version_on_disk": _version_on_disk(path),
                          "location": os.path.dirname(os.path.dirname(path))})
        elif _PANEL.search(args):
            found.append({"pid": row["pid"], "kind": "control-panel", "version": None, "location": None})
    return found


def report() -> Dict[str, Any]:
    """``{servers, warnings}``: every server of this user, this process included when it is one."""
    with _mutex:
        listed = ([dict(_own["record"], this_process=True)] if _own else []) + others()
    unlisted = without_entry({os.getpid()} | {row["pid"] for row in listed})
    if unlisted:
        # The python.exe of a Windows venv starts the real one, with the same arguments.
        launchers = {(row.get("parent"), row.get("kind")) for row in listed}
        unlisted = [row for row in unlisted if (row["pid"], row["kind"]) not in launchers]
    servers = [{key: row.get(key) for key in ("pid", "kind", "version", "started_at", "location", "this_process")
                if row.get(key) is not None} for row in listed] + (unlisted or [])
    warnings = []
    for row in unlisted or ():
        warnings.append(
            f"An older version of this server is running (pid {row['pid']}"
            + (f", from {row['location']}" if row["location"] else "") + "). It keeps its Resolve lock in its "
            "temp folder, so when that folder is not the usual one, it and a newer server can both drive "
            "Resolve at the same time. Restart the program that started it.")
    if unlisted is None:
        warnings.append("The process list could not be read, so a server from before this list existed would not be seen.")
    versions = sorted({str(row["version"]) for row in listed if row.get("version")})
    if len(versions) > 1:
        warnings.append(f"Servers of different versions are running ({', '.join(versions)}). "
                        "Restart the programs that started the older ones.")
    return {"servers": servers, "warnings": warnings}


def start(version: str, kind: str) -> None:
    """Announce this process and log a warning about older servers beside it. Never raises."""
    try:
        announce(version, kind)
    except OSError as exc:
        logger.warning("this server is not on the list of running servers: %s", exc)

    def look() -> None:
        try:
            for warning in report()["warnings"]:
                logger.warning(warning)
        except Exception as exc:  # a diagnosis must not stop a server
            logger.debug("could not look for other servers: %s", exc)

    # Reading the process table can take seconds on Windows.
    threading.Thread(target=look, name="running-servers", daemon=True).start()
