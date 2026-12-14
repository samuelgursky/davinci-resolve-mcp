"""The child process that holds the Resolve connection. See ``resolve_isolated``.

It serves the connection with the in-app bridge's own runtime until its standard
input ends, which happens when the server ends in whatever way.
"""
from __future__ import annotations

import faulthandler
import json
import os
import shutil
import socket
import sys
import threading
from typing import Any, Dict, Tuple

from src.utils import bridge_deadlines, resolve_bridge, resolve_bridge_ops

#: The server ends a stuck child at the call's limit. This much later it must be gone itself.
_GRACE_SECONDS = 15.0


class _Operations(resolve_bridge_ops.ResolveOperations):
    """More room than inside Resolve, where the table is kept small for Resolve's sake."""

    MAX_HANDLES = 65536


class _UnixServer(resolve_bridge._Server):
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)


class _Bridge(resolve_bridge.Bridge):
    def start(self) -> "_Bridge":
        address = self.config["address"]
        # Port 0: the system picks a free one.
        self._server = _UnixServer(address, self) if address else resolve_bridge._Server(("127.0.0.1", 0), self)
        self._thread = threading.Thread(target=self._server.serve_forever, name="ResolveBridge", daemon=True)
        self._thread.start()
        return self

    def _run(self, operation: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # A library that never returns may also keep every Python thread from running, and
        # then nothing here would notice that the server has gone. This timer is not Python's.
        faulthandler.dump_traceback_later(
            bridge_deadlines.policy(operation, arguments)[0] + _GRACE_SECONDS, exit=True)
        try:
            return super()._run(operation, arguments)
        finally:
            faulthandler.cancel_dump_traceback_later()


def _end_with_the_server(address: Any) -> None:
    while os.read(0, 4096):  # not sys.stdin: a thread in it makes the interpreter abort when it ends
        pass
    if address:
        shutil.rmtree(os.path.dirname(address), ignore_errors=True)
    os._exit(0)


def _connect() -> Any:
    from src.utils.platform import setup_environment
    from src.utils.resolve_connection import open_native

    setup_environment()
    # Registered per process, so the server's own registration does not reach this one.
    library_folder = os.path.dirname(os.environ.get("RESOLVE_SCRIPT_LIB") or "")
    if os.name == "nt" and os.path.isdir(library_folder):
        os.add_dll_directory(library_folder)
    import DaVinciResolveScript as dvr_script

    return open_native(dvr_script)


def _serve(setup: Dict[str, Any]) -> Tuple[Dict[str, Any], Any]:
    """(what to tell the server, the running bridge)."""
    resolve = _connect()
    if resolve is None:
        return {"connected": False}, None
    home = [os.path.expanduser("~")]
    operations = _Operations(resolve, media_roots=home, output_roots=home, max_items=_Operations.MAX_HANDLES // 2)
    bridge = _Bridge(resolve, {"host": "127.0.0.1", "port": 0, "token": setup["token"],
                               "auth_clock_skew_seconds": 60, "address": setup["address"]},
                     resolve_bridge_ops.make_dispatch(operations)).start()
    address = setup["address"] or list(bridge._server.server_address)
    return {"connected": True, "address": address, "pid": os.getpid()}, bridge


def main() -> None:
    # Standard output carries one line to the server, who then stops reading it. What the
    # library prints goes to standard error instead, or it would block on a full pipe.
    answers = os.dup(1)
    try:
        os.dup2(2, 1)
    except OSError:  # no standard error
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    setup = json.loads(sys.stdin.buffer.readline())
    threading.Thread(target=_end_with_the_server, args=(setup["address"],), daemon=True).start()
    faulthandler.dump_traceback_later(bridge_deadlines.CHANGE_SECONDS, exit=True)
    try:
        answer, bridge = _serve(setup)
    except Exception as exc:
        answer, bridge = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}, None
    faulthandler.cancel_dump_traceback_later()
    os.write(answers, json.dumps(answer).encode("utf-8") + b"\n")
    os.close(answers)
    if bridge is not None:
        threading.Event().wait()
