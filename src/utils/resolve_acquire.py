"""The one decision both Python servers make before every tool call: get a Resolve.

The compound server (`src/server.py`) and the granular server
(`src/granular/common.py`) each had their own `get_resolve()`. They started as
copies and drifted: the compound one learned that failing to connect is not the
same as nothing running, and stopped launching a second application on top of a
Resolve that was already open; the granular one never did, and kept opening
Studio on every tool call on a machine where only the free edition was running.
The same bug, fixed once and still shipped, because the fix lived in one copy.

So the decision lives here and both servers call it. What stays in each server
is what genuinely differs or what tests patch by name: its cached handle, how it
connects, how it launches, and the launch call itself. Those are read from the server module at call time,
never captured, so `mock.patch.object(server, "_try_connect", ...)` and the
offline guard's stand-ins keep working exactly as they did.

A host module provides:

    resolve                    the cached handle, or None (read and written)
    logger                     its logger
    _is_resolve_handle_live(h) does a cached handle still answer?
    _try_connect()             connect once; set and return `resolve`, or None
    resolve_is_running()       True / False / None when it cannot be told
    _resolve_runtime           optional: module with `scripting_preference()`
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Tuple

from src.utils import resolve_runtime as _default_runtime
from src.utils.resolve_connection import configured_remote_host, remote_not_answering

ALREADY_LOCAL = (
    "DaVinci Resolve is already running but is not answering the scripting API, "
    "so it will NOT be launched again. External scripting is already set to "
    "Local, so quit and relaunch Resolve; the preference needs no change."
)
NOT_SCRIPTABLE = (
    "DaVinci Resolve is already running but is not answering the scripting API, "
    "so it will NOT be launched again. Either enable Preferences > General > "
    "'External scripting using' = Local (Studio only), or, on the free edition, "
    "use the in-app bridge: install it and run Workspace > Scripts > resolve_bridge "
    "— once running it is used automatically, no environment variable needed."
)
UNDETERMINED = "Could not determine whether Resolve is running; not launching it."
LAUNCHING = "Resolve not running, attempting to launch automatically..."
NOT_LAUNCHING = "Resolve not running; this read does not launch it."

_launch_allowed = contextvars.ContextVar("resolve_mcp_launch_allowed", default=True)


@contextmanager
def never_launch() -> Iterator[None]:
    """Within the block `decide` never asks for a launch.

    For reads a host makes on its own, such as MCP resources: nobody asked for an
    application to open.
    """
    token = _launch_allowed.set(False)
    try:
        yield
    finally:
        _launch_allowed.reset(token)


def decide(host: Any) -> Tuple[Optional[Any], bool]:
    """(handle, should_launch) for `host`.

    A live handle and False when one is cached or a connection succeeds.
    (None, True) only when nothing is running, which is the one case where
    launching is right. (None, False) when Resolve is up but not answering, or
    when it cannot be told whether it is up: nothing is launched then. The same
    when a configured remote Resolve does not answer.

    Failing to connect is NOT the same as nothing running, and conflating them
    opened an application nobody asked for. The free edition refuses external
    scripting by design, so on a machine where only it is running the connection
    always fails, and launching then starts *Studio*, a second and different
    application, on every tool call.

    The launch itself is left to the caller. It is a three-line step, and
    keeping the call in the server's own module keeps the launcher's caller
    (which the offline test guard reports) the server that asked.
    """
    current = host.resolve
    if current is not None and host._is_resolve_handle_live(current):
        return current, False
    if current is not None:
        from src.utils import render_target
        render_target.forget_targets()
    host.resolve = None

    if host._try_connect():
        return host.resolve, False

    remote = configured_remote_host()
    if remote:
        host.logger.error(" ".join(remote_not_answering(remote)))
        return None, False

    already_running = host.resolve_is_running()
    if already_running:
        runtime = getattr(host, "_resolve_runtime", None) or _default_runtime
        if runtime.scripting_preference()["local"]:
            host.logger.error(ALREADY_LOCAL)
        else:
            host.logger.error(NOT_SCRIPTABLE)
        return None, False
    if already_running is None:
        host.logger.warning(UNDETERMINED)
        return None, False

    if not _launch_allowed.get():
        host.logger.info(NOT_LAUNCHING)
        return None, False

    host.logger.info(LAUNCHING)
    return None, True
