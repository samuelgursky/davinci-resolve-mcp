"""Per-client timeline locks for a server that serves several MCP clients.

A networked server lets several clients drive one Resolve. Pinning a call to a
timeline (`timeline_id`) stops a write landing on the wrong timeline, but it
does not stop a second client from editing the timeline the first is working
on. A lock does: while client A holds the lock on a timeline, every timeline
write from another client that would land on it is refused with
`TIMELINE_LOCKED` before anything runs. Reads, dry runs and writes to other
timelines are unaffected, and the holder writes as before.

A lock lives in the server process and belongs to one MCP client session. It
lapses on its own, so a client that crashes or forgets cannot hold a timeline
forever:

- when the holder disconnects (its session is gone);
- when the holder has made no request for `RESOLVE_MCP_TIMELINE_LOCK_IDLE`
  seconds (default 1800);
- when the server restarts.

What a lock does not cover: writes from outside this process (another server
instance, the control panel, a person in the Resolve UI) and calls made with no
MCP client (the batch CLI). Those have no client to refuse.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional

from src.utils import client_session

DEFAULT_IDLE_SECONDS = 1800.0
IDLE_ENV = "RESOLVE_MCP_TIMELINE_LOCK_IDLE"

_LOCK = threading.Lock()
#: timeline id -> {timeline, project, client, locked_at, note}
_LOCKS: Dict[str, Dict[str, Any]] = {}


def idle_limit() -> float:
    try:
        value = float(os.environ.get(IDLE_ENV, DEFAULT_IDLE_SECONDS))
    except ValueError:
        return DEFAULT_IDLE_SECONDS
    return value if value > 0 else DEFAULT_IDLE_SECONDS


def _lapse_reason(rec: Dict[str, Any], now: float) -> Optional[str]:
    """Why a lock no longer holds, or None while it does."""
    owner = client_session.client_record(rec["client"]["id"])
    if owner is None or not owner.get("connected"):
        return "holder_disconnected"
    last = float(owner.get("last_seen") or rec.get("locked_at") or now)
    if now - last > idle_limit():
        return "holder_idle"
    return None


def _prune_locked(now: float) -> List[Dict[str, Any]]:
    lapsed = []
    for tid, rec in list(_LOCKS.items()):
        reason = _lapse_reason(rec, now)
        if reason:
            _LOCKS.pop(tid, None)
            lapsed.append({**rec, "lapsed": reason})
    return lapsed


def any_locks() -> bool:
    """Cheap test the write gate makes before reading any timeline."""
    return bool(_LOCKS)


def _public(rec: Dict[str, Any], me: Optional[str], now: float) -> Dict[str, Any]:
    out = dict(rec)
    out["held_seconds"] = round(now - float(rec.get("locked_at") or now), 1)
    out["yours"] = me is not None and rec["client"]["id"] == me
    return out


def holder(timeline_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The live lock on `timeline_id`, or None."""
    if not timeline_id:
        return None
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        rec = _LOCKS.get(str(timeline_id))
        return _public(rec, client_session.current_client_id(), now) if rec else None


def acquire(timeline: Dict[str, str], project: Optional[Dict[str, str]],
            client: Dict[str, Any], note: Optional[str] = None) -> Dict[str, Any]:
    """Lock `timeline` ({id, name}) for `client`.

    Returns {"acquired": True, "lock": ...} or {"acquired": False, "held_by": ...}.
    Locking a timeline you already hold refreshes the note and is not an error.
    """
    tid = str(timeline["id"])
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        existing = _LOCKS.get(tid)
        if existing and existing["client"]["id"] != client["id"]:
            return {"acquired": False, "held_by": _public(existing, client["id"], now)}
        rec = {
            "timeline": {"id": tid, "name": timeline.get("name")},
            "project": dict(project) if project else None,
            "client": dict(client),
            "locked_at": existing["locked_at"] if existing else now,
            "note": note if note is not None else (existing or {}).get("note"),
        }
        _LOCKS[tid] = rec
        return {"acquired": True, "already_held": bool(existing),
                "lock": _public(rec, client["id"], now)}


def release(timeline_id: str, client_id: str) -> Dict[str, Any]:
    """Release a lock the caller holds. Never releases another client's lock."""
    tid = str(timeline_id)
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        rec = _LOCKS.get(tid)
        if rec is None:
            return {"released": False, "reason": "not_locked"}
        if rec["client"]["id"] != client_id:
            return {"released": False, "reason": "held_by_another_client",
                    "held_by": _public(rec, client_id, now)}
        _LOCKS.pop(tid, None)
        return {"released": True, "lock": _public(rec, client_id, now)}


def release_all(client_id: str) -> int:
    with _LOCK:
        mine = [tid for tid, rec in _LOCKS.items() if rec["client"]["id"] == client_id]
        for tid in mine:
            _LOCKS.pop(tid, None)
        return len(mine)


def list_locks() -> Dict[str, Any]:
    now = time.time()
    me = client_session.current_client_id()
    with _LOCK:
        lapsed = _prune_locked(now)
        rows = [_public(rec, me, now) for rec in _LOCKS.values()]
    rows.sort(key=lambda r: r.get("locked_at") or 0)
    return {"locks": rows, "count": len(rows), "lapsed": lapsed,
            "idle_limit_seconds": idle_limit()}


def _reset_for_test() -> None:
    with _LOCK:
        _LOCKS.clear()
