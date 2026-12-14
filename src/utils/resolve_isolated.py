"""The Resolve connection in a child process, which can be ended when a call never returns.

Nothing can interrupt a Resolve call from inside the process that made it. With
``RESOLVE_MCP_ISOLATED_CONNECTION=1`` the connection is made by a child process
(``resolve_isolated_child``) that serves it exactly as the in-app bridge does: same
protocol, same token check, same proxies, same limits (``bridge_deadlines``). A call
that misses its limit gets the error it would get from that bridge, and the child is
ended together with whatever it had started. The next call starts a new one.

Nothing is sent again: an edit without an answer is OUTCOME_UNKNOWN. An object
belongs to the child it came from and is refused (``stale_handle``) once that one is gone.

The child ends by itself when this process does. On macOS and Linux it listens on a
socket in a private folder; on Windows on a port of 127.0.0.1, where the token is
what keeps others out.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple, Union

from src.utils.bounded_work import kill_process_tree
from src.utils.resolve_bridge_client import (
    CONNECT_SECONDS, BridgeCallError, BridgeProxy, BridgeTransport, BridgeUnavailable)

logger = logging.getLogger("resolve-mcp.isolated-connection")

ENV_ENABLE = "RESOLVE_MCP_ISOLATED_CONNECTION"
#: Starting Python, loading Blackmagic's library and reaching Resolve, together.
START_SECONDS = 30.0
_REAP_SECONDS = 5.0
#: macOS allows 104 bytes for a socket's path, Linux 108.
_MAX_SOCKET_PATH = 100
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# -c and not a script path: that would put this folder, with its platform.py, first on sys.path.
_CHILD = ("import sys; sys.path[:] = [sys.argv[1]] + [p for p in sys.path if p]; "
          "from src.utils.resolve_isolated_child import main; main()")

_lock = threading.Lock()  # around starting and replacing the child
_current: Optional["IsolatedTransport"] = None
_last_stuck: Optional[Dict[str, Any]] = None

Address = Union[str, Tuple[str, int]]


def enabled() -> bool:
    return str(os.environ.get(ENV_ENABLE, "")).strip().lower() in {"1", "true", "yes", "on"}


class _Child:
    """One child process and the folder its socket is in."""

    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(48)
        self.folder: Optional[str] = None
        address: Optional[str] = None
        if os.name != "nt":
            self.folder = tempfile.mkdtemp(prefix="resolve-")
            if len(os.fsencode(self.folder)) > _MAX_SOCKET_PATH - 2:
                os.rmdir(self.folder)
                self.folder = tempfile.mkdtemp(prefix="resolve-", dir="/tmp")
            address = os.path.join(self.folder, "s")
        try:
            # A group of its own, so that the whole tree can be ended at once.
            own_group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                         else {"start_new_session": True})
            self.process = subprocess.Popen(
                [sys.executable, "-c", _CHILD, _ROOT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **own_group)
        except BaseException:
            self._remove_folder()
            raise
        try:
            # stdin stays open: its end tells the child that this process is gone.
            self.process.stdin.write(json.dumps({"token": self.token, "address": address}).encode("utf-8") + b"\n")
            self.process.stdin.flush()
        except OSError:
            pass  # it ended already; reading its answer says so

    def ready(self, seconds: float) -> Optional[Dict[str, Any]]:
        """What the child says once it has tried to connect. None when the time is up."""
        box = []
        reader = threading.Thread(target=lambda: box.append(self.process.stdout.readline()), daemon=True)
        reader.start()
        reader.join(seconds)
        if not box:
            return None
        try:
            return dict(json.loads(box[0]))
        except ValueError:
            return {"error": "the process for the Resolve connection ended before it was ready"}

    def end(self, *, stuck: bool = False) -> None:
        """End the child; a stuck one together with everything it started.

        Only a stuck one: Blackmagic's library may have started the script server that
        Resolve and other programs now use, and that has to outlive an ordinary end.
        """
        if stuck and self.process.returncode is None:
            kill_process_tree(self.process.pid)
        try:
            self.process.stdin.close()  # what a child that can still listen ends on
        except OSError:
            pass
        try:
            self.process.wait(_REAP_SECONDS)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()
        self._remove_folder()

    def _remove_folder(self) -> None:
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)


class _ChildSocket(BridgeTransport):
    """The bridge's client on the child's own socket."""

    def __init__(self, address: Address, token: str, *, timeout: Optional[float] = None) -> None:
        super().__init__({"host": "127.0.0.1", "port": 0, "token": token}, timeout=timeout)
        self._address = address

    def _connect(self, seconds: float) -> socket.socket:
        seconds = min(seconds, CONNECT_SECONDS)
        if not isinstance(self._address, str):
            return socket.create_connection(self._address, timeout=seconds)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(seconds)
            sock.connect(self._address)
        except BaseException:
            sock.close()
            raise
        return sock

    def _aside(self, seconds: Optional[float]) -> BridgeTransport:
        return _ChildSocket(self._address, self._token, timeout=seconds)


class IsolatedTransport(_ChildSocket):
    """The connection to one child. Once that child is gone, every call is refused."""

    def __init__(self, child: _Child, address: Address) -> None:
        super().__init__(address, child.token)
        self.child = child
        #: Why the child is gone; None while it is there.
        self.ended: Optional[str] = None
        #: (call, since when) of the request being waited for, for `status`.
        self.working_on: Optional[Tuple[str, float]] = None

    def end(self, why: str, *, stuck: bool = False) -> None:
        if self.ended is None:
            self.ended = why
            self.child.end(stuck=stuck)
            self._drop()

    def _activity(self) -> str:
        return ""  # `_give_up` says more, and the child may not be able to answer at all

    def request(self, operation: str, arguments: Dict[str, Any]) -> Any:
        name = str(arguments.get("method") or operation)
        with self._lock:
            if self.ended is not None:
                raise BridgeCallError(
                    "stale_handle",
                    f"this Resolve object came from a connection that is gone ({self.ended}). {name} was not "
                    "sent. Get the object again and read the project before going on.")
            started = time.monotonic()
            self.working_on = (name, started)
            try:
                return super().request(operation, arguments)
            except BridgeCallError as exc:
                if exc.code == "bridge_timeout" or getattr(exc, "outcome_unknown", False):
                    self._give_up(exc, name, time.monotonic() - started)
                raise
            finally:
                self.working_on = None

    def _unavailable(self, exc: OSError) -> BridgeUnavailable:
        self.end("its process ended by itself")
        return BridgeUnavailable(f"The process that held the Resolve connection ended by itself ({exc}). "
                                 "The next call starts a new one.")

    def _give_up(self, exc: BridgeCallError, name: str, seconds: float) -> None:
        """End the child, and put into the error what can be known without it."""
        global _last_stuck
        call = {"call": name, "seconds": round(seconds, 1)}
        what = "process_ended" if self.ended else "stuck"
        if self.ended is None:
            self.end(f"{name} had no answer after {seconds:.0f}s", stuck=True)
            _last_stuck = {**call, "at": time.time()}
        try:
            from src.utils import resolve_observer  # it reads our status

            facts = resolve_observer.observe()
            observed = {"summary": facts["summary"], "process": facts["process"]}
        except Exception as problem:  # the evidence must not replace the error it belongs to
            observed = {"summary": f"Nothing could be read from outside ({type(problem).__name__})."}
        exc.details.update({what: call, "observed": observed})  # in place: the change journal holds it too
        exc.message += f" The next call makes a new connection. {observed['summary']}"
        exc.args = (f"{exc.code}: {exc.message}",)


def _start() -> Optional[IsolatedTransport]:
    child = _Child()
    try:
        answer = child.ready(START_SECONDS)
        if answer is None:
            raise BridgeCallError("bridge_timeout", f"Resolve did not accept a connection within {START_SECONDS:g}s")
        if answer.get("error"):
            raise BridgeCallError("connection_failed", str(answer["error"]))
        if answer.get("connected"):
            address = answer["address"]
            transport = IsolatedTransport(child, address if isinstance(address, str) else tuple(address))
            logger.info("Resolve is connected through a process of its own (pid %s)", answer.get("pid"))
            return transport
    except BaseException:
        child.end()
        raise
    child.end()
    return None


def connect() -> Optional[BridgeProxy]:
    """Resolve through the child process, or None when there is no Resolve to reach.

    A child whose connection still answers is used again. One that no longer does held
    a Resolve that has gone, so it is replaced.
    """
    global _current
    with _lock:
        if _current is not None and _current.ended is None:
            root = _root(_current)
            try:
                if root.GetVersion():
                    return root
            except (AttributeError, BridgeUnavailable):
                pass
            except BridgeCallError as exc:
                if exc.code == "bridge_timeout":
                    raise
            _current.end("Resolve was gone")
        _current = _start()
        return _root(_current) if _current is not None else None


def _root(transport: IsolatedTransport) -> BridgeProxy:
    return BridgeProxy(transport, "resolve", type_name="Resolve", shape="resolve")


def close() -> None:
    """End the child, if there is one."""
    global _current
    with _lock:
        if _current is not None:
            _current.end("it was closed")
        _current = None


def status() -> Dict[str, Any]:
    """What the connection is doing. Asks nobody and takes no lock."""
    transport = _current
    connected = transport is not None and transport.ended is None
    working = transport.working_on if connected else None
    return {
        "status": "ok", "source": "this server's own record", "connected": connected,
        "working_on": {"call": working[0], "seconds": round(time.monotonic() - working[1], 1)} if working else None,
        "last_stuck": {"call": _last_stuck["call"], "waited_seconds": _last_stuck["seconds"],
                       "age_seconds": round(max(0.0, time.time() - _last_stuck["at"]), 1)} if _last_stuck else None,
    }
