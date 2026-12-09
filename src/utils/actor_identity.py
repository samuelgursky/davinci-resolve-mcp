"""Instance-level actor identity for ledger and destructive-op records.

Design decision (2026-06-09): the supported concurrency target is a single
editor running multiple clients — a stdio server, a networked server, the
control panel, and the batch CLI may all drive one Resolve. Records therefore
identify the INSTANCE that performed an op, not a per-request client; finer
per-client fingerprints can layer on in a multi-user future without changing
this surface.

Each entry point declares itself once at startup via set_instance():

    stdio          — the default MCP server over stdio
    network-sse    — the networked server (SSE transport)
    network-http   — the networked server (streamable-http transport)
    control-panel  — the analysis dashboard process
    batch-cli      — the headless batch runner

actor_string() is the compact form persisted in DB columns: "<instance>:<pid>".

A networked process serves several MCP clients at once, so there the pid alone
does not say who acted. Inside a request on a networked instance the string
gains the client: "<instance>:<pid>:<client-id>", and current_actor() adds a
`client` block ({id, name, version}). stdio has exactly one client per process,
so its records keep the two-part form.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

_instance = "stdio"

KNOWN_INSTANCES = ("stdio", "network-sse", "network-http", "control-panel", "batch-cli")


def set_instance(kind: str) -> None:
    """Declare what kind of process this is. Unknown kinds are kept verbatim."""
    global _instance
    kind = str(kind or "").strip() or "stdio"
    _instance = kind


def get_instance() -> str:
    return _instance


def is_networked() -> bool:
    """True for a process serving MCP over a network transport."""
    return _instance.startswith("network-")


def _networked_client() -> Optional[Dict[str, Any]]:
    if not is_networked():
        return None
    from src.utils import client_session

    return client_session.current_client()


def current_actor() -> Dict[str, Any]:
    actor: Dict[str, Any] = {"instance": _instance, "pid": os.getpid()}
    client = _networked_client()
    if client:
        actor["client"] = client
    return actor


def actor_string() -> str:
    base = f"{_instance}:{os.getpid()}"
    client = _networked_client()
    return f"{base}:{client['id']}" if client else base
