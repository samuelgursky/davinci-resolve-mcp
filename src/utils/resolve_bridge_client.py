"""Client side of the in-app bridge: a proxy that looks exactly like Resolve.

The point is that **existing call sites do not change**. Code written against the
native API —

    resolve.GetProjectManager().GetCurrentProject().GetMediaPool()

— works verbatim against a `BridgeProxy`. Each attribute access returns a
callable that signs a request, sends it over loopback to the script running
inside Resolve, and rehydrates the answer. Live Resolve objects come back as
opaque handles wrapped in further proxies, so chains of arbitrary depth work.

## Why a proxy rather than a mapping layer

The MCP server already holds the thorough layer: confirm tokens, path
allowlists, timeline versioning, dry-run/confirm gates, the destructive-action
registry. All of it sits *above* this and keeps working unchanged. A mapping
layer would mean a second validation surface at the bridge boundary, and two
safety layers that must agree are a drift risk rather than extra safety.

## Transparency includes the ugly parts

`False` is returned as `False`, not raised. Resolve signals failure that way far
more often than it raises, and every existing call site was written knowing it.
Converting it here would silently change the meaning of code that already handles
it correctly. The bridge's *named* operations do apply `false_is_error`; the
proxy deliberately does not.

## What it does not hide

- **Latency.** Every call is a loopback round trip. With a new connection per
  call that was ~0.4 ms on macOS and 1-14 ms on Windows (#327); the connection
  is now kept open between calls (~0.17 ms on macOS). Fine for hundreds of
  calls, noticeable for tens of thousands — enumerating a large timeline
  item-by-item is the shape that bites.
- **Bridge absence.** If the in-Resolve script is not running, construction fails
  with a clear message rather than pretending; there is nothing to fall back to.
- **Incomplete replies.** A returned container longer than the surface's
  `max_items` comes back short. That used to be invisible, and a short list is
  indistinguishable from a genuinely short result — an 864-clipInfo
  `AppendToTimeline` returned 500 items and a caller counted them as the whole
  answer. The surface now reports every drop and `_BoundMethod` surfaces it
  (`transport.truncations`, plus a warning naming the method).

  For a call that changes something it warns rather than raising, deliberately:
  the native call has already *run* by the time the reply is encoded, so raising
  would turn completed Resolve work — a placed 864-item assembly — into an error
  and orphan the result. The honest handling is for the caller to stop treating a returned list as a count, which
  is why the tools that report item counts re-read them from the timeline.

  A *read* that comes back short is refused (`incomplete_reply`): nothing has
  happened yet, and an edit planned from part of a timeline is wrong.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils import bridge_deadlines, change_journal
from src.utils import resolve_bridge as _bridge

logger = logging.getLogger("resolve-mcp.bridge-client")

DEFAULT_CONFIG_PATH = Path.home() / ".config/davinci-resolve-mcp/bridge.json"
#: Env override, so a caller can point at a non-default bridge without editing code.
ENV_CONFIG_PATH = "DAVINCI_RESOLVE_BRIDGE_CONFIG"
#: Forces the bridge: it becomes the only transport tried, so its faults surface
#: directly. Absent does NOT mean "never try the bridge" — `connect_resolve` falls
#: back to it when a direct transport yields nothing, which is what lets the free
#: edition work with no configuration beyond starting the in-Resolve script.
ENV_ENABLE = "DAVINCI_RESOLVE_BRIDGE"

#: Operations this client cannot work without. The in-Resolve script is a *copy*
#: taken at install time, so it can be older than the client — and a stale bridge
#: must fail at connect with an actionable message, not mid-session on every
#: attribute access. `list_methods` is required because without it the proxy
#: cannot answer `hasattr` truthfully, which silently breaks capability detection,
#: and `get_attribute` because every absent name is looked up through it.
REQUIRED_BRIDGE_OPERATIONS = ("call", "list_methods", "get_attribute", "release_handles", "health")

#: The most a connect may take, whatever the call itself is allowed.
CONNECT_SECONDS = 30.0
#: After a lost reply to a change: how long to look for the bridge (a reload takes
#: it away for a moment), and how often.
RECONNECT_WINDOW_S = 5.0
RECONNECT_POLL_S = 0.1
#: One reply. An enumeration of a long timeline is over a megabyte.
MAX_REPLY_BYTES = 2 * _bridge.MAX_REPLY_BYTES

#: Reuse a kept-alive connection only if it has been idle less than this. It is
#: below the bridge's KEEPALIVE_IDLE_S, so the bridge never closes a connection
#: the client is about to send on (#327).
KEEPALIVE_REUSE_S = 20.0


class BridgeUnavailable(RuntimeError):
    """The in-Resolve bridge could not be reached. Not a fallback condition."""


class BridgeCallError(RuntimeError):
    """The bridge refused or failed a call, carrying its stable code."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


class BridgeOutcomeUnknown(BridgeCallError):
    """A change was sent and nobody can say whether it ran. Never repeat it blindly."""

    #: Read by attribute, so that a caller need not import this optional module.
    outcome_unknown = True

    def __init__(self, message: str) -> None:
        super().__init__("outcome_unknown", message)


def config_path() -> Path:
    override = os.environ.get(ENV_CONFIG_PATH)
    return Path(override).expanduser() if override else DEFAULT_CONFIG_PATH


def bridge_enabled() -> bool:
    """Opt-in only — an unset env var must not change existing behaviour."""
    return str(os.environ.get(ENV_ENABLE, "")).strip().lower() in {"1", "true", "yes", "on"}


class _ReplyTimeout(Exception):
    """The request was sent and no reply came in time."""


class BridgeTransport:
    """An authenticated loopback connection, kept open between requests (#327).

    Every request is still signed with its own nonce and timestamp; only the
    TCP connection is reused. A bridge that predates keep-alive never says
    `keep_alive: true`, and the client then closes after each reply, exactly as
    it did before.

    Each call waits as long as `bridge_deadlines.policy` allows it; `timeout`
    replaces that with one limit for every call.

    A reply can be lost although Resolve did the work. A read is then asked
    again. A change is repeated only under the same request id and only to a
    bridge that remembers ids, which runs it at most once; anything else is
    `BridgeOutcomeUnknown`.
    """

    def __init__(self, config: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        self.host = config["host"]
        self.port = int(config["port"])
        self._token = config["token"]
        self.timeout = None if timeout is None else float(timeout)
        #: Propagated to proxies decoded from this transport's replies.
        self.strict_attributes = True
        #: type name -> frozenset of method names, scoped to **this** transport.
        #: Per-transport rather than per-class because the method set is the
        #: answer to "what does this Resolve build have", and two builds can be
        #: bridged from one process — the differential harness does exactly that.
        #: A shared cache would let free 21's surface answer for Studio 19, which
        #: is the precise question `list_methods` exists to get right.
        self.method_cache: Dict[str, frozenset] = {}
        self.cache_lock = threading.Lock()
        # The in-Resolve side serialises native calls anyway; serialising here too
        # keeps request/response pairing simple and matches the _bridge_lock
        # discipline the rest of the server already follows.
        self._lock = threading.RLock()
        #: Replies the surface reported as incomplete, newest last: one row per
        #: (method, dropped, total). Kept so a caller that suspects a short
        #: enumeration can prove it instead of inferring it from a count that
        #: looks plausible. Bounded — this is a diagnostic, not a log.
        self.truncations: List[Dict[str, Any]] = []
        self.truncation_count = 0    # the list above keeps only the latest ones
        self._sock: Optional[socket.socket] = None
        self._reader = None
        self._idle_since = 0.0
        #: Names the bridge's record of request ids; None for a bridge without one.
        self._memory: Optional[str] = None

    def close(self) -> None:
        """Close the kept-alive connection, if any."""
        with self._lock:
            self._drop()

    def _drop(self) -> None:
        for closable in (self._reader, self._sock):
            if closable is not None:
                try:
                    closable.close()
                except OSError:
                    pass
        self._sock = self._reader = None

    def _connect(self, seconds: float) -> socket.socket:
        return socket.create_connection((self.host, self.port), timeout=min(seconds, CONNECT_SECONDS))

    def _reusable(self) -> bool:
        """Is the kept-alive connection still good? Closed ones are found here, before
        a request is sent on one and its fate is in doubt."""
        if self._sock is None or time.monotonic() - self._idle_since >= KEEPALIVE_REUSE_S:
            return False
        try:
            self._sock.settimeout(0)
            self._sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return True
        except OSError:
            pass
        return False

    def _exchange(self, line: bytes, seconds: float) -> Tuple[bool, bytes]:
        """(was the whole request sent, reply line or b"" when the connection ended first)."""
        if not self._reusable():
            self._drop()
            try:
                # A connect that times out means no bridge, never a dialog: the
                # kernel completes the handshake even while a modal dialog blocks
                # Resolve. Windows retries a refused loopback SYN for ~2 s, so a
                # short timeout fires here before the refusal does (#278).
                sock = self._connect(seconds)
            except OSError as exc:
                raise self._unavailable(exc) from exc
            self._sock, self._reader = sock, sock.makefile("rb")
        try:
            self._sock.settimeout(seconds)
            self._sock.sendall(line)
        except OSError:
            # The line ends in the newline the bridge waits for, so a request that
            # was not sent to the end is never run.
            self._drop()
            return False, b""
        try:
            raw = self._reader.readline(MAX_REPLY_BYTES + 1)
        except (TimeoutError, socket.timeout) as exc:
            self._drop()
            raise _ReplyTimeout from exc
        except OSError:
            raw = b""
        if len(raw) > MAX_REPLY_BYTES:
            self._drop()
            raise BridgeCallError("reply_too_large", "the call ran, but its answer is too large to read")
        if not raw.endswith(b"\n"):
            self._drop()
            return True, b""
        return True, raw

    def note_truncation(self, method: str, truncated: Any) -> None:
        """Record and announce a reply the surface could not carry in full."""
        if not isinstance(truncated, dict):
            return
        row = {"method": method, **truncated}
        with self._lock:
            self.truncations.append(row)
            self.truncation_count += 1
            del self.truncations[:-32]
        # Shapes here come off the wire from a bridge that may be older than
        # this client, so nothing is indexed or assumed present.
        containers = truncated.get("containers")
        first = containers[0] if isinstance(containers, list) and containers else {}
        logger.warning(
            "bridge reply for %s was TRUNCATED: %s of %s elements dropped (limit %s). "
            "The returned list is not a count — re-read the object instead.",
            method, truncated.get("dropped"),
            first.get("total") if isinstance(first, dict) else None,
            truncated.get("limit"),
        )

    def _unavailable(self, exc: OSError) -> BridgeUnavailable:
        return BridgeUnavailable(
            "Cannot reach the in-Resolve bridge on "
            f"{self.host}:{self.port} ({exc}). Start it from "
            "Workspace > Scripts > resolve_bridge."
        )

    def _aside(self, seconds: Optional[float]) -> "BridgeTransport":
        """A second connection, for what must not wait behind the call this one is in."""
        return BridgeTransport({"host": self.host, "port": self.port, "token": self._token}, timeout=seconds)

    def control(self, operation: str) -> Any:
        """`health` or `shutdown`, also while another thread waits for a long call."""
        if self._lock.acquire(blocking=False):
            try:
                return self.request(operation, {})
            finally:
                self._lock.release()
        aside = self._aside(self.timeout)
        try:
            return aside.request(operation, {})
        finally:
            aside.close()

    def _activity(self) -> str:
        """What the bridge says Resolve is doing, for an error message; "" when it does not say."""
        probe = self._aside(2.0)
        try:
            running = (probe._deliver("health", {}, 2.0, False).get("result") or {}).get("running")
            if isinstance(running, dict):
                return f" The bridge is up and Resolve has been on {running.get('call')} for {running.get('seconds')}s."
        except (BridgeUnavailable, BridgeCallError, _ReplyTimeout):
            pass
        finally:
            probe.close()
        return ""

    def _line(self, operation: str, arguments: Dict[str, Any], request_id: str, **extra: Any) -> bytes:
        payload = {
            "protocol": _bridge.PROTOCOL_VERSION,
            "id": request_id,
            "timestamp": int(time.time()),
            "nonce": secrets.token_urlsafe(24),
            "operation": operation,
            "arguments": arguments,
            **extra,
        }
        payload["signature"] = _bridge.sign_request(self._token, payload)
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > _bridge.MAX_REQUEST_BYTES:
            raise BridgeCallError("request_too_large", "request exceeds the bridge limit")
        return line

    def request(self, operation: str, arguments: Dict[str, Any]) -> Any:
        try:
            return self._request(operation, arguments)
        except BridgeOutcomeUnknown as exc:
            # Here and not where it is caught: many callers turn any exception into a plain failure.
            change_journal.note_unknown(str(arguments.get("method") or operation), exc.details)
            raise

    def _request(self, operation: str, arguments: Dict[str, Any]) -> Any:
        seconds, changes = bridge_deadlines.policy(operation, arguments)
        if self.timeout is not None:
            seconds = self.timeout
        name = arguments.get("method") if operation == "call" else operation
        with self._lock:
            try:
                response = self._deliver(operation, arguments, seconds, changes)
            except _ReplyTimeout as exc:
                if changes:
                    raise BridgeOutcomeUnknown(
                        f"{name} was sent to Resolve and had not answered after {seconds:g}s. It may still "
                        f"finish, so do not repeat it before reading the project.{self._activity()}") from exc
                raise BridgeCallError(
                    "bridge_timeout",
                    "Resolve did not answer in time — check for an open modal dialog, "
                    f"which blocks its scripting API entirely.{self._activity()}",
                ) from exc
            if response.get("keep_alive") is True and self._sock is not None:
                self._idle_since = time.monotonic()
            else:
                self._drop()
        if response.get("ok") is not True:
            error = response.get("error") or {}
            code = str(error.get("code", "bridge_error"))
            message = str(error.get("message", "the bridge refused the call"))
            if code == "outcome_unknown":
                raise BridgeOutcomeUnknown(f"{name}: {message}. Read the project before doing it again.")
            raise BridgeCallError(code, message, error.get("details") if isinstance(error.get("details"), dict) else {})
        return response.get("result")

    def _deliver(self, operation: str, arguments: Dict[str, Any], seconds: float, changes: bool) -> Dict[str, Any]:
        """Send one request until it has an answer, and run a change at most once."""
        name = arguments.get("method") if operation == "call" else operation
        request_id = str(uuid.uuid4())
        deadline = time.monotonic() + seconds
        repeatable = changes and operation not in bridge_deadlines.LIFECYCLE_OPERATIONS
        extra: Dict[str, Any] = {"remember": True} if repeatable else {}
        attempts = 0
        give_up = None  # set once a change was sent and its reply lost
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            # Less than this client waits, so that a request that never got its
            # turn is reported as that, not as a timeout.
            extra["queue_limit"] = round(min(remaining * 0.8, _bridge.MAX_QUEUE_LIMIT_S), 3)
            line = self._line(operation, arguments, request_id, **extra)
            unreachable: Optional[BridgeUnavailable] = None
            sent, raw = False, b""
            try:
                sent, raw = self._exchange(line, remaining)
            except BridgeUnavailable as exc:
                if give_up is None:
                    raise
                unreachable = exc
            if raw:
                try:
                    response = self._parse_reply(raw, request_id)
                except BridgeCallError as exc:
                    if changes:
                        raise BridgeOutcomeUnknown(
                            f"The answer to {name} could not be read ({exc.message}). It may have run, so do "
                            "not repeat it before reading the project.") from exc
                    raise
                self._note_memory(response)
                running = (response.get("error") or {}).get("code") == "request_in_progress"
                if not running:
                    return response
                if time.monotonic() >= deadline:
                    raise _ReplyTimeout
                time.sleep(RECONNECT_POLL_S)
                continue
            attempts += 1
            if give_up is None and (not sent or not changes):
                if attempts > 1:
                    raise BridgeCallError("bridge_protocol_error", "bridge closed without replying")
                continue
            if give_up is None and repeatable and self._memory:
                give_up = time.monotonic() + RECONNECT_WINDOW_S
                extra["resend_to"] = self._memory
                continue
            if give_up is None or time.monotonic() >= give_up:
                raise BridgeOutcomeUnknown(
                    f"The bridge went away before answering {name}. It may have run, so do not repeat it "
                    "before reading the project.") from unreachable
            time.sleep(RECONNECT_POLL_S)

    def _note_memory(self, response: Dict[str, Any]) -> None:
        memory = response.get("memory")
        self._memory = memory if isinstance(memory, str) else None

    def _parse_reply(self, raw: bytes, request_id: str) -> Dict[str, Any]:
        """Decode one reply line; any malformed reply also retires the connection."""
        try:
            return self._decode_reply(raw, request_id)
        except BridgeCallError:
            self._drop()
            raise

    @staticmethod
    def _decode_reply(raw: bytes, request_id: str) -> Dict[str, Any]:
        try:
            response = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BridgeCallError("bridge_protocol_error", "bridge returned invalid JSON") from exc
        if not isinstance(response, dict):
            raise BridgeCallError("bridge_protocol_error", "bridge returned a non-object")
        if response.get("id") is None and response.get("ok") is False:
            return response  # refused before it was read: no free slot, or not a request
        if response.get("id") != request_id:
            # Mismatched ids mean interleaved responses; failing loudly beats
            # handing a caller another request's answer.
            raise BridgeCallError("bridge_protocol_error", "bridge response id does not match")
        return response


def _encode_argument(value: Any) -> Any:
    """Send a proxy back as the handle it stands for.

    A dict whose keys are not all strings goes as ``{"__pairs__": [[k, v], ...]}``.
    JSON object keys are always strings, so ``{resolve.AUDIO_SYNC_MODE: ...}``
    would otherwise reach Resolve keyed by ``"1.0"`` instead of the constant, and
    Resolve ignores keys it does not recognise (AutoSyncAudio returned False on
    21.0.4.5 for exactly this reason). The bridge rebuilds the dict with the
    original keys. A dict that itself has a ``"__pairs__"`` or ``"__handle__"`` key
    goes the same way, so the markers are never ambiguous on the wire.
    """
    if isinstance(value, BridgeProxy):
        return {"__handle__": value._handle}
    if isinstance(value, dict):
        if all(isinstance(k, str) and k not in ("__pairs__", "__handle__") for k in value):
            return {k: _encode_argument(v) for k, v in value.items()}
        return {"__pairs__": [[k, _encode_argument(v)] for k, v in value.items()]}
    if isinstance(value, (list, tuple)):
        return [_encode_argument(v) for v in value]
    return value


_HANDLE_KEYS = {"__handle__", "__type__", "__shape__"}


def _decode_value(transport: BridgeTransport, value: Any) -> Any:
    """Rehydrate a reply: handles become proxies, recursively."""
    if isinstance(value, dict):
        handle = value.get("__handle__")
        if isinstance(handle, str) and handle.startswith("h:") and value.keys() <= _HANDLE_KEYS:
            return BridgeProxy(transport, handle, type_name=value.get("__type__"),
                               shape=value.get("__shape__"),
                               strict_attributes=getattr(transport, "strict_attributes", True))
        pairs = value.get("__pairs__")
        if len(value) == 1 and isinstance(pairs, list) and all(isinstance(p, list) and len(p) == 2 for p in pairs):
            return {k: _decode_value(transport, v) for k, v in pairs}
        return {k: _decode_value(transport, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_value(transport, v) for v in value]
    return value


# Fusion's own objects under-report themselves, and unlike Resolve's they cannot
# be probed. `dir()` on a Fusion Tool lists 38 names — with "Composition"
# appearing twice — and omits GetAttrs/SetAttrs, which are documented Fusion Tool
# methods that work perfectly when called: measured on free 21.0.3.7 over this
# bridge, GetAttrs returned {TOOLS_Name: "Blur1", TOOLS_RegID: "Blur"} and
# SetAttrs renamed the tool. Resolve fabricates a callable for ANY name, so
# `dir()` is the only evidence of absence that exists — which means a name it
# omits cannot be recovered by probing, only by knowing.
#
# This is a curated exception, not a relaxation of the strict proxy. It applies
# only to names that are documented Fusion methods, and only on an object whose
# own method list identifies it as a Fusion object. Resolve API capability
# detection — `getattr(item, "CreateMagicMask", None)` — answers exactly as
# before, which is what the strict proxy exists to protect.
#
# Symptom when this is missing: `fusion_comp add_tool` calls tool.GetAttrs() to
# build its return value, so the action died with "has no attribute 'GetAttrs'
# in this Resolve build" and took every server-authored Fusion graph with it.
_FUSION_UNENUMERATED_METHODS = frozenset({"GetAttrs", "SetAttrs"})

#: Names that positively identify a Fusion Tool, Composition, Input or Output, as
#: opposed to a Resolve API object. Drawn from what `dir()` DOES report on each.
_FUSION_OBJECT_MARKERS = frozenset({
    "ConnectInput", "FindMainInput", "GetControlPageNames",   # Tool
    "AddTool", "FindTool", "GetToolList",                     # Composition
    "ConnectTo", "GetConnectedOutput", "GetKeyFrames",        # Input
    "GetConnectedInputs",                                     # Output
})


def _refuse_incomplete(name: str, truncated: Any) -> None:
    """Raise when a read came back short: see "Incomplete replies" in the module docstring."""
    if isinstance(truncated, dict):
        raise BridgeCallError(
            "incomplete_reply",
            f"{name} returned more than the bridge carries in one reply (limit {truncated.get('limit')}, "
            f"{truncated.get('dropped')} left out), so the answer is not used. Read it in smaller pieces.",
            truncated,
        )


class _BoundMethod:
    """One callable method on a proxied object."""

    __slots__ = ("_transport", "_handle", "_name")

    def __init__(self, transport: BridgeTransport, handle: str, name: str) -> None:
        self._transport = transport
        self._handle = handle
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs:
            raise TypeError(
                f"{self._name}() was called with keyword argument(s) "
                f"{sorted(kwargs)} through the in-app bridge, which proxies "
                "Resolve calls positionally. Pass every argument positionally "
                "(Resolve's own signatures accept it) — e.g. "
                "StartRendering([job_ids], False) instead of "
                "StartRendering([job_ids], isInteractiveMode=False)."
            )
        result = self._transport.request(
            "call",
            {"target": self._handle, "method": self._name,
             "args": [_encode_argument(a) for a in args], "pairs": True},
        )
        truncated = (result or {}).get("truncated")
        if bridge_deadlines.is_read(self._name):
            _refuse_incomplete(self._name, truncated)
        self._transport.note_truncation(self._name, truncated)
        return _decode_value(self._transport, (result or {}).get("value"))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<bridge method {self._handle}.{self._name}>"


class BridgeProxy:
    """Stands in for a live Resolve object reached over the bridge.

    Attribute access yields a callable, so any chain the existing code uses
    behaves as it would against the native object. Return values are never
    cached: Resolve's own proxies are views onto mutable state, and caching
    would hand callers a stale answer.

    **Attribute existence IS checked**, and that is not optional. A naive
    `__getattr__` proxy answers `hasattr(obj, anything)` with True, so
    capability detection — `getattr(timeline, "CreateMagicMask", None)`, of which
    this codebase has ~50 instances — silently passes for methods the running
    Resolve build does not have. The call then fails somewhere else with an
    unrelated error instead of refusing cleanly at the check.

    So an unknown name raises `AttributeError`, exactly as the native object
    would.

    **Method sets are cached by provenance, never by type name.** Every live
    Resolve object reports `type(obj).__name__ == "PyRemoteObject"` — measured on
    21.0.3.7, where the Resolve root carries 34 methods, Project 49 and
    TimelineItem 88, all under that single name. Caching on it let the first
    object touched define `hasattr` for every object after it: `GetProjectManager()`
    came back holding the *Resolve root's* method set, so `.GetCurrentProject()`
    raised AttributeError and any chain longer than one call was broken. Nothing
    caught it in unit tests because the fakes have distinct class names.

    Provenance — "whatever `resolve.GetProjectManager` returns" — discriminates
    properly and costs the bridge nothing. It is a *hint* (it assumes one method
    always returns one shape), so **absence is re-verified against the object
    itself** before raising. A wrong or stale hint therefore cannot manufacture a
    missing method, which is the only direction that breaks capability detection;
    in the other direction it yields a method that fails when called, which is
    what native Resolve does for every name anyway.
    """

    __slots__ = ("_transport", "_handle", "_type_name", "_shape", "_strict")

    def __init__(self, transport: BridgeTransport, handle: str, *, type_name: Optional[str] = None,
                 shape: Optional[str] = None, strict_attributes: bool = True) -> None:
        object.__setattr__(self, "_transport", transport)
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_type_name", type_name)
        object.__setattr__(self, "_shape", shape)
        # `strict_attributes=False` permits any name, i.e. the naive-proxy
        # behaviour where hasattr is always True. Only for talking to a bridge
        # too old to support `list_methods`; `connect()` refuses those outright,
        # so this is an explicit opt-in for diagnostics, never the default.
        object.__setattr__(self, "_strict", strict_attributes)

    def _cache_key(self) -> str:
        # Never `_type_name`: it is `PyRemoteObject` for every live object.
        return self._shape or self._handle

    def _methods(self, *, refresh: bool = False) -> frozenset:
        # Cached on the transport, so sibling objects from one bridge share a
        # single fetch while a second bridge keeps its own answer.
        cache = self._transport.method_cache
        key = self._cache_key()
        if not refresh:
            cached = cache.get(key)
            if cached is not None:
                return cached
        result = self._transport.request("list_methods", {"target": self._handle}) or {}
        names = frozenset(result.get("methods") or ())
        with self._transport.cache_lock:
            cache[result.get("shape") or key] = names
            cache[key] = names
        return names

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            # Not a Resolve name, and the bridge refuses them. Interpreter and
            # library probes (dunders, `_repr_html_`) must simply find nothing.
            raise AttributeError(name)
        if self._strict and name not in self._methods():
            # Only now pay for a fresh look. Absence is the answer that has to be
            # right — it is what `getattr(tl, "CreateMagicMask", None)` acts on —
            # and the cached set is keyed on a provenance hint, so it is not
            # allowed to be the last word on it.
            if name not in self._methods(refresh=True):
                # Not a method. It may still be an API *constant*: `EXPORT_AAF`,
                # `AUDIO_SYNC_*` and friends are plain attributes that `dir()`
                # does not list, and returning them is the difference between a
                # working conform export and one that silently posts the string
                # "EXPORT_AAF" to Resolve.
                probe = self._transport.request("get_attribute",
                                                {"target": self._handle, "name": name, "pairs": True}) or {}
                if probe.get("kind") == "value":
                    _refuse_incomplete(name, probe.get("truncated"))
                    return _decode_value(self._transport, probe.get("value"))
                if (name in _FUSION_UNENUMERATED_METHODS
                        and self._methods() & _FUSION_OBJECT_MARKERS):
                    # A Fusion object omitting one of its own documented
                    # methods — see _FUSION_UNENUMERATED_METHODS.
                    return _BoundMethod(self._transport, self._handle, name)
                # Matches native semantics: hasattr() is False, getattr(..., None)
                # is None, and a capability check refuses instead of guessing.
                # A `callable` answer lands here too — Resolve fabricates one for
                # any name, so it is not evidence the attribute exists.
                raise AttributeError(
                    f"{self._shape or self._type_name or 'Resolve object'} has no attribute "
                    f"{name!r} in this Resolve build"
                )
        return _BoundMethod(self._transport, self._handle, name)

    # -- subscripts ---------------------------------------------------------
    #
    # Fusion hands out its Input objects by subscript, `tool["Blend"]`, and keys
    # an animated input with `tool["Blend"][time] = value`. Without these two the
    # server's `fusion_comp` add_keyframe, add_modifier and bulk_set_expressions
    # failed on the bridge with "'BridgeProxy' object is not subscriptable" while
    # working against a native object (issue #451).

    def __getitem__(self, key: Any) -> Any:
        result = self._item_request("get_item", {"target": self._handle, "key": key, "pairs": True}) or {}
        _refuse_incomplete(f"[{key!r}]", result.get("truncated"))
        return _decode_value(self._transport, result.get("value"))

    def __setitem__(self, key: Any, value: Any) -> None:
        self._item_request("set_item", {"target": self._handle, "key": key,
                                        "value": _encode_argument(value)})

    #: Defining `__getitem__` alone would make every proxy iterable through the
    #: old sequence protocol: `iter(proxy)` and `x in proxy` would send
    #: `proxy[0]`, `proxy[1]`, ... over the bridge. Native Resolve objects are not
    #: iterable, and a proxy must not become so by accident.
    __iter__ = None

    def _item_request(self, operation: str, arguments: Dict[str, Any]) -> Any:
        try:
            return self._transport.request(operation, arguments)
        except BridgeCallError as exc:
            if exc.code != "operation_not_allowed":
                raise
            # Optional rather than in REQUIRED_BRIDGE_OPERATIONS: an older bridge
            # still serves everything else, so it should keep connecting.
            raise BridgeCallError(
                exc.code,
                "The running in-Resolve bridge is older than this client and cannot "
                "subscript objects (tool[input]). The script inside Resolve is a copy "
                "taken at install time. Fix: re-run `python scripts/install_resolve_bridge.py`, "
                "then stop and restart Workspace > Scripts > resolve_bridge.",
                exc.details,
            ) from exc

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<BridgeProxy {self._handle}>"

    # -- lifecycle helpers, not part of the Resolve API -------------------

    def bridge_health(self) -> Dict[str, Any]:
        """The bridge's own health payload — not a Resolve method."""
        return self._transport.control("health")

    def bridge_release_handles(self, handles: Optional[List[str]] = None) -> Dict[str, Any]:
        """Drop handles the bridge is holding. Long sessions should call this."""
        return self._transport.request(
            "release_handles", {} if handles is None else {"handles": handles}
        )

    def bridge_shutdown(self) -> Dict[str, Any]:
        """Stop the in-Resolve listener so Workspace ▸ Scripts can start it again.

        Does not wait: the reply is written before the listener goes away, and
        there is nothing to come back to.
        """
        return self._transport.control("shutdown")

    def bridge_reload(self, *, wait: bool = True, timeout: float = 30.0,
                      poll_seconds: float = 0.1) -> Dict[str, Any]:
        """Re-import the in-Resolve runtime from disk, in place.

        This is what makes the bridge iterable: re-run the installer, call this,
        and the new code is live without touching Resolve's UI.

        Waiting is keyed on the surface's `session` id rather than on health
        merely answering, because for a short window after the reply the *old*
        listener is still accepting connections — a naive "wait until health
        works" returns immediately, against the code being replaced.

        **Every handle from before is dead.** The new session mints new ids, so
        existing proxies raise `stale_handle` and must be re-fetched from a root.

        A new session alone does not prove new code: when the new files cannot be
        loaded the bridge comes back on the old ones. So the runtime that answers
        has to be the one that was on disk (`reload_failed` otherwise). In the
        result, `runtime_changed` says whether the files differed from what ran
        before, and `matches_this_server` whether they are this repository's; both
        are None for a bridge too old to report its runtime.
        """
        before = self.bridge_health() or {}
        try:
            result = dict(self._transport.request("reload", {}) or {})
        except BridgeOutcomeUnknown:
            if not wait:
                raise
            result = {}  # the new session, if one appears, settles it
        if not wait:
            return result
        deadline = time.monotonic() + timeout
        last_error: Optional[Exception] = None
        while time.monotonic() < deadline:
            time.sleep(poll_seconds)
            try:
                health = self.bridge_health() or {}
            except (BridgeUnavailable, BridgeCallError) as exc:
                last_error = exc  # expected while the listener is down
                continue
            session = health.get("session")
            if session and session != before.get("session"):
                self._transport.method_cache.clear()
                runtime, wanted = health.get("runtime"), result.pop("runtime", None)
                if health.get("reload_error") or (wanted and runtime != wanted):
                    raise BridgeCallError(
                        "reload_failed",
                        "the new runtime could not be loaded, so the bridge is serving the previous version"
                        + (f" ({health['reload_error']})" if health.get("reload_error") else "")
                        + ". Re-run `python scripts/install_resolve_bridge.py`, then reload again.",
                    )
                ours = _bridge.runtime_fingerprint(os.path.dirname(os.path.abspath(_bridge.__file__)))
                return {**result, "session": session, "reloaded": True,
                        "runtime_changed": None if runtime is None else runtime != before.get("runtime"),
                        "matches_this_server": None if runtime is None else runtime == ours,
                        "operations": health.get("operations")}
        raise BridgeCallError(
            "reload_timeout",
            f"the bridge did not come back within {timeout:g}s"
            + (f" (last error: {last_error})" if last_error else "")
            + ". Check the script's output inside Resolve — a reload that fails to "
              "import keeps serving the previous runtime.",
        )


def connect(*, timeout: Optional[float] = None, require_enabled: bool = True) -> BridgeProxy:
    """Return a Resolve-shaped proxy backed by the in-app bridge.

    Raises `BridgeUnavailable` rather than returning None so a caller cannot
    accidentally treat "no bridge" as "no Resolve" and carry on.
    """
    if require_enabled and not bridge_enabled():
        raise BridgeUnavailable(
            f"This caller required an explicitly-enabled bridge: set {ENV_ENABLE}=1, "
            "or call connect(require_enabled=False) to use the bridge as a fallback."
        )
    path = config_path()
    try:
        config = _bridge.load_config(str(path))
    except _bridge.BridgeConfigError as exc:
        raise BridgeUnavailable(
            f"Bridge configuration unusable ({exc}). Run "
            "`python scripts/install_resolve_bridge.py` first."
        ) from exc

    transport = BridgeTransport(config, timeout=timeout)
    proxy = BridgeProxy(transport, "resolve", type_name="Resolve", shape="resolve")
    # Prove the far end is alive now, rather than failing on the first real call
    # somewhere deep in a tool.
    health = transport.request("health", {})
    available = set((health or {}).get("operations") or ())
    missing = [op for op in REQUIRED_BRIDGE_OPERATIONS if op not in available]
    if missing:
        raise BridgeUnavailable(
            "The running in-Resolve bridge is older than this client and is "
            f"missing {missing}. The script inside Resolve is a copy taken at "
            "install time, so it does not update when the repository does. Fix: "
            "re-run `python scripts/install_resolve_bridge.py`, then stop and "
            "restart Workspace > Scripts > resolve_bridge."
        )
    logger.info(
        "connected to the in-Resolve bridge: %s %s (%s)",
        (health or {}).get("product"), (health or {}).get("version"), (health or {}).get("edition"),
    )
    return proxy
