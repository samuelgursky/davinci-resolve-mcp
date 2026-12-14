"""Which MCP client the current request comes from.

A networked server (`--transport streamable-http` or `sse`) serves several
clients at once: two agents, or an agent and a person's chat client. Each
connected client gets its own MCP session. Before this module the server could
not tell those sessions apart. They shared confirm tokens (one client could
spend a token minted for another), every record was stamped with the same
actor, and a `RESOLVE_BUSY` reply could not say which client held Resolve.

The MCP SDK sets a context variable (`request_ctx`) for the length of each
request. It names the session the request arrived on and carries the client's
`initialize` parameters. anyio copies context variables into the worker thread a
tool body runs on, so a tool body can read it there too. This module turns that
session into a short, stable id and keeps a small table of the clients seen.

Outside a request (the control panel, the batch CLI, a unit test) there is no
session. Every function here then returns None or an empty list, and every
caller treats None as "client unknown": nothing is bound, nothing is refused.

Liveness: the SDK drops its session object when a client disconnects. The table
holds the session weakly, so an entry is marked disconnected once that object is
collected. `last_seen` is reported as well, because garbage collection is not
prompt.
"""
from __future__ import annotations

import threading
import time
import uuid
import weakref
from collections import deque
from contextlib import contextmanager
from typing import Any, Deque, Dict, Iterator, List, Optional

_LOCK = threading.Lock()
#: Clients whose session object is gone, for the next holder of _LOCK to record.
#: The finalizer that fills it runs wherever the garbage collector does, also in a
#: thread that holds _LOCK, so it must take no lock itself.
_GONE: Deque[str] = deque()
#: session object -> client id. Weak, so a finished session can be collected.
_IDS: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()
#: client id -> record. Records outlive their session, marked disconnected,
#: until pruned (see _MAX_RECORDS).
_RECORDS: Dict[str, Dict[str, Any]] = {}
_MAX_RECORDS = 64


def _request_session() -> Any:
    try:
        from mcp.server.lowlevel.server import request_ctx
    except Exception:  # SDK missing or reshaped: no client is known
        return None
    try:
        ctx = request_ctx.get()
    except LookupError:
        return None
    return getattr(ctx, "session", None)


def _client_info(session: Any) -> Dict[str, Optional[str]]:
    params = getattr(session, "client_params", None)
    info = getattr(params, "clientInfo", None)
    name = getattr(info, "name", None)
    version = getattr(info, "version", None)
    return {
        "name": str(name) if name else None,
        "version": str(version) if version else None,
    }


@contextmanager
def _table() -> Iterator[None]:
    """Hold the table, with the clients that left meanwhile marked as disconnected."""
    with _LOCK:
        while _GONE:
            rec = _RECORDS.get(_GONE.popleft())
            if rec is not None:
                rec["connected"] = False
                rec["disconnected_at"] = time.time()
        yield


def _prune_locked() -> None:
    if len(_RECORDS) <= _MAX_RECORDS:
        return
    gone = sorted(
        (rec for rec in _RECORDS.values() if not rec.get("connected")),
        key=lambda rec: rec.get("last_seen", 0),
    )
    for rec in gone[: len(_RECORDS) - _MAX_RECORDS]:
        _RECORDS.pop(rec["id"], None)


def _id_for(session: Any) -> Optional[str]:
    if session is None:
        return None
    with _table():
        try:
            existing = _IDS.get(session)
        except TypeError:  # not weak-referenceable: cannot track it safely
            return None
        if existing is not None:
            return existing
        client_id = uuid.uuid4().hex[:8]
        try:
            _IDS[session] = client_id
        except TypeError:
            return None
        now = time.time()
        _RECORDS[client_id] = {
            "id": client_id,
            **_client_info(session),
            "connected": True,
            "first_seen": now,
            "last_seen": now,
            "requests": 0,
            "last_request": None,
        }
        _prune_locked()
    weakref.finalize(session, _GONE.append, client_id)
    return client_id


def current_client_id() -> Optional[str]:
    """Short id of the client making the current request, or None outside one."""
    return _id_for(_request_session())


def current_client() -> Optional[Dict[str, Any]]:
    """`{id, name, version}` for the current request's client, or None."""
    session = _request_session()
    client_id = _id_for(session)
    if client_id is None:
        return None
    with _table():
        rec = _RECORDS.get(client_id) or {}
        # clientInfo arrives with initialize; refresh in case the first request
        # we saw raced it.
        if not rec.get("name"):
            rec.update(_client_info(session))
        return {"id": client_id, "name": rec.get("name"), "version": rec.get("version")}


def client_label(client: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """`name#id` (or just the id) for messages and records; None when unknown."""
    client = client if client is not None else current_client()
    if not client:
        return None
    name = client.get("name")
    return f"{name}#{client['id']}" if name else str(client["id"])


def note_request(label: Optional[str] = None) -> Optional[str]:
    """Count a request against the current client. Returns its id, or None."""
    client_id = current_client_id()
    if client_id is None:
        return None
    with _table():
        rec = _RECORDS.get(client_id)
        if rec is not None:
            rec["requests"] = int(rec.get("requests") or 0) + 1
            rec["last_seen"] = time.time()
            rec["connected"] = True
            if label:
                rec["last_request"] = label
    return client_id


def client_record(client_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """A copy of one client's record, or None if this process never saw it."""
    if not client_id:
        return None
    with _table():
        rec = _RECORDS.get(client_id)
        return dict(rec) if rec is not None else None


def list_clients() -> List[Dict[str, Any]]:
    """Every client this process has seen, most recently active first."""
    now = time.time()
    with _table():
        rows = [dict(rec) for rec in _RECORDS.values()]
    for row in rows:
        row["idle_seconds"] = round(max(0.0, now - float(row.get("last_seen") or now)), 1)
    rows.sort(key=lambda r: r.get("last_seen") or 0, reverse=True)
    return rows


def _reset_for_test() -> None:
    with _table():
        _GONE.clear()
        _IDS.clear()
        _RECORDS.clear()
