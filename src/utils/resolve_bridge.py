"""Authenticated loopback bridge that runs *inside* DaVinci Resolve.

External scripting is a Studio feature: `fusionscript` refuses a connection from
a foreign process on the free edition. Through 21.0.x the in-app path was not gated —
Blackmagic's README documented the Workspace ▸ Scripts menu with no edition
qualifier, and a script launched from it is handed the same `resolve` object Studio
exposes (measured on free 21.0.3.7). This module is that script: it re-exports a
*named, allowlisted* operation surface over 127.0.0.1 so the MCP server can drive
Resolve on any edition that still runs Python scripts in-app. Resolve 21.1 moved
Python scripting to Studio; on free 21.1 the Scripts menu no longer lists `.py`
files (#203, Fedora 44), and whether the Console still runs Python is unconfirmed.

This is the documented in-app path, not a circumvention of the licence check —
but Blackmagic could close it, so treat this tier as supported-until-it-isn't.

## Runs on Resolve's embedded interpreter

Standard library only. No numpy, no MCP, no project imports — this file is copied
next to a `bridge.json` into Resolve's Scripts folder and must import cleanly
there.

## Lifecycle: both host models are handled

Whether a Scripts-menu script runs in Resolve's own interpreter or as a child
`fuscript` process is version- and platform-dependent, and getting it wrong is
fatal in opposite directions:

- as a **child process**, a daemon thread dies the instant the script returns,
  so the listener must block;
- **in-process**, blocking would wedge Resolve's script execution forever.

Rather than guess, `serve()` detects which it is (see `_host_model`) and does the
right thing for each. `probe_host_model()` reports the same detection without
starting a listener, which is how the question gets answered empirically.

## Security

- Binds 127.0.0.1 only, never a routable interface.
- Every request is HMAC-SHA256 signed over its canonical form; the shared secret
  never travels on the wire.
- Timestamp freshness **plus** one-use nonces, with the nonce cache retained for
  twice the skew — see `_NONCE_RETENTION_FACTOR` for why one skew is not enough.
- Bounded before authentication: one total deadline for the whole first request
  (sending a byte now and then does not extend it), a byte cap enforced before
  any allocation, and connection slots of their own, so an unauthenticated local
  process can neither pin threads or memory inside Resolve nor keep clients out.
- Operations are **named and allowlisted**. A method-name prefix match is a
  spelling convention, not a security boundary: `startswith("Delete")` admits
  `DeleteProject`, and arbitrary `Import`/`Export` admit arbitrary paths.

## A request runs once

A reply can be lost (a dropped connection, a reload) after Resolve did the work,
and a client that then repeats the call makes the edit twice. So a changing
request carries `remember`, and `RequestMemory` keeps its id: a second request
with the same id gets the first reply or is refused, never run. The ids are also
written to disk before the call runs, because a restart loses everything else. A
request that waited for its turn longer than the client allowed, or whose client
has gone, is refused and not run.

`health` and `shutdown` do not queue behind a running call: they are what a
client needs while one is stuck.

## Stopping without restarting Resolve

Because the listener blocks, the script that started it cannot be re-run while it
is alive, and the copy of the runtime inside Resolve's Scripts folder is taken at
install time — so a repository change leaves a *stale* bridge with no way back
short of quitting Resolve. `request_stop()` gives a client the two ways out:

- ``exit``   — stop, so Workspace ▸ Scripts can start it again;
- ``reload`` — stop, re-import the runtime from disk, and start again in the same
  process, needing no UI interaction at all.

`validate_runtime_sources()` is what makes the second one safe: the new sources
must compile *before* the running listener is asked to stop, so a syntax error
is refused by a bridge that is still serving rather than discovered by one that
has already gone.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

PROTOCOL_VERSION = "1.0"

#: Nonces must outlive the window in which their request is still timestamp-fresh.
#: Accepting |now - ts| <= skew while pruning at now - skew leaves a replay hole
#: the width of the skew for a future-dated request: the nonce is forgotten while
#: the timestamp is still valid. Retaining for 2x the skew closes it.
_NONCE_RETENTION_FACTOR = 2

#: Pre-auth bounds. A local process that has not authenticated must not be able
#: to hold a thread or force an allocation inside Resolve's interpreter.
MAX_REQUEST_BYTES = 1_048_576
PREAUTH_READ_TIMEOUT_S = 5.0
MAX_CONCURRENT_CONNECTIONS = 16
#: Post-auth: how long sending a reply may take. It does not bound the call in
#: Resolve, which nothing can interrupt; see `queue_limit` for the ones waiting.
OPERATION_TIMEOUT_S = 300.0
#: How long an authenticated connection may sit idle between requests (#327).
#: One TCP connection per request cost a handshake plus a TIME_WAIT socket per
#: call: ~6 ms a call on Windows, and a read-only suite left ~1,200 sockets in
#: TIME_WAIT, enough at sustained load to exhaust a narrow ephemeral range. A
#: connection whose last reply carried `keep_alive: true` stays open this long.
#: The client retires an idle connection well before this (KEEPALIVE_REUSE_S in
#: the client), so the server never closes one a request is already in flight on.
KEEPALIVE_IDLE_S = 30.0
#: Connections that may wait for their first request, and that may sit idle after
#: one. Each has its own limit, apart from the requests being served, and past it
#: the oldest is closed: a newcomer is never turned away because of them.
MAX_LOGIN_CONNECTIONS = 16
MAX_IDLE_CONNECTIONS = 16
#: How long a request waits for its turn when it does not say (`queue_limit`): the
#: clients that do not say give up after 30 s. And the most one may ask for.
QUEUE_LIMIT_S = 30.0
MAX_QUEUE_LIMIT_S = 3600.0
#: How long `health` waits for the running call before it answers without Resolve.
HEALTH_WAIT_S = 0.25
#: One reply. Far above any real one; past it the client gets an error that says so.
MAX_REPLY_BYTES = 64 * 1_048_576
#: Replies after which the connection is closed instead of kept: the request was
#: never authenticated, so nothing vouches for the peer.
_CLOSE_AFTER_CODES = frozenset({
    "invalid_request", "protocol_mismatch", "unauthorized", "stale_request", "replayed_request",
})

#: How a running bridge may be asked to stop. `exit` leaves nothing listening;
#: `reload` asks the launcher to re-import the runtime and start again.
STOP_MODES = ("exit", "reload")
#: The runtime files the launcher imports, and therefore what `reload` must be
#: able to compile before anyone is asked to stop.
RUNTIME_MODULES = ("resolve_bridge.py", "resolve_bridge_ops.py")
#: How long `serve()` waits for in-flight requests to finish before closing the
#: listener, so the reply to `shutdown` reaches the client that asked for it.
STOP_DRAIN_TIMEOUT_S = 5.0
#: The ids of the changing requests that were started, next to the bridge config.
REQUEST_LOG_NAME = "bridge-requests.log"

#: Parent-process names that mean "this script is a child of Resolve".
#: `scripts/resolve_bridge_probe.py` duplicates this list because it must be
#: self-contained inside Resolve's Scripts folder; a test asserts they agree.
PARENT_MARKERS = ("resolve", "fuscript", "fusion")

_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_SIGNATURE_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}\Z")


class BridgeConfigError(RuntimeError):
    pass


# ── protocol ─────────────────────────────────────────────────────────────────


def canonical_request(request: Dict[str, Any]) -> bytes:
    """The exact signed representation — everything except the signature."""
    unsigned = {k: v for k, v in request.items() if k != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sign_request(token: str, request: Dict[str, Any]) -> str:
    return hmac.new(token.encode("utf-8"), canonical_request(request), hashlib.sha256).hexdigest()


def signature_is_valid(token: str, request: Dict[str, Any], signature: str) -> bool:
    if not isinstance(signature, str):
        return False
    return hmac.compare_digest(
        sign_request(token, request).encode("ascii"),
        signature.encode("utf-8", "surrogatepass"),
    )


# ── host model detection ─────────────────────────────────────────────────────


def _host_model(
    *,
    getppid: Callable[[], int] = os.getppid,
    process_name_of: Optional[Callable[[int], str]] = None,
    self_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Is this script running inside Resolve's own interpreter, or as a child?

    **Asks about this process, not the parent.** The parent-name approach fails
    on the sandboxed App Store build: `ps` on another process is blocked, the
    name comes back empty, and the script looks like it has no Resolve ancestor
    when in fact it is a child of one (measured: script pid 97667, parent pid
    97258, name unreadable). Defaulting that to "in-process" starts a listener
    that dies the moment the script returns — on the exact edition the bridge
    exists for.

    Reading `sys.executable` needs no permission at all. If *this* interpreter is
    Resolve's own binary we are in-process; anything else (fuscript, a python
    binary) is a child. The parent name is kept as corroboration when readable,
    never as the decision.

    Returns a dict rather than a bool so the reasoning is inspectable: this
    decision changes whether `serve()` blocks, and a silent wrong answer either
    wedges Resolve or kills the bridge instantly.
    """
    executable = self_executable if self_executable is not None else (sys.executable or "")
    parent_pid = getppid()
    reader = process_name_of or _process_name
    parent_name = reader(parent_pid) or ""

    # In-process means THIS interpreter is Resolve itself. A Resolve-launched
    # child runs fuscript or a python binary, neither of which is the app. The
    # binary is `Resolve` on macOS, `Resolve.exe` on Windows, `resolve` on Linux.
    self_is_host = re.split(r"[\\/]", executable.rstrip("/"))[-1].lower() in ("resolve", "resolve.exe")
    parent_looks_like_resolve = any(m in parent_name.lower() for m in PARENT_MARKERS)
    is_child = not self_is_host

    if self_is_host:
        reason = (
            f"this interpreter is Resolve itself ({executable!r}) — the module stays alive after "
            "the script returns, so blocking would wedge Resolve's script execution"
        )
    elif parent_looks_like_resolve:
        reason = (
            f"this interpreter is {executable!r} with parent {parent_name!r} — a Resolve-launched "
            "child, so a daemon thread would die when the script returns and the listener must block"
        )
    else:
        reason = (
            f"this interpreter is {executable!r}, which is not Resolve"
            + (f" (parent {parent_name!r})" if parent_name else " (parent name unreadable — normal "
               "under the App Store sandbox, where ps on another process is blocked)")
            + " — treated as a child process, so the listener blocks. A bridge that exits early is "
              "recoverable by re-running the script; a listener that never starts is not."
        )
    return {
        "model": "child_process" if is_child else "in_process",
        "parent_pid": parent_pid,
        "parent_name": parent_name,
        "self_executable": executable,
        "self_is_resolve": self_is_host,
        "parent_corroborates": parent_looks_like_resolve,
        "blocking_required": is_child,
        "reason": reason,
    }


def _process_name(pid: int) -> str:
    """Best-effort process name; empty string when it cannot be read."""
    if os.name == "nt":
        return _windows_process_name(pid)
    try:  # Linux
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        pass
    try:  # macOS
        import subprocess

        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False,
        )
        return (out.stdout or "").strip()
    except Exception:  # pragma: no cover - defensive
        return ""


def _windows_process_name(pid: int) -> str:  # pragma: no cover - exercised on Windows
    """Image name for a pid via Win32, or "" when it cannot be read.

    ctypes rather than `tasklist`: the bridge polls this, and spawning a console
    process every second inside Resolve is both slow and visible.
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = _win_kernel32()
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(260)
            buf = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            return os.path.basename(buf.value)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


# Win32 constants used for parent-liveness detection.
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_SYNCHRONIZE = 0x00100000
_WIN_WAIT_OBJECT_0 = 0x0
_WIN_WAIT_TIMEOUT = 0x102
_WIN_ERROR_INVALID_PARAMETER = 87


def _win_kernel32():  # pragma: no cover - exercised on Windows
    """kernel32 with prototypes declared.

    Undeclared, ctypes treats the returned HANDLE as a 32-bit `c_int` while a
    Win64 HANDLE is 64 bits. That is safe here by documented contract — Windows
    keeps handle values within 32 bits for 32/64-bit interop, and observed
    values are in the low thousands — but relying on it silently means the next
    reader has to re-derive that argument, so declare the signatures instead.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _process_is_alive(pid: int) -> Optional[bool]:
    """True / False / None when it genuinely cannot be determined.

    `None` matters: this module's standing rule is that a bridge which exits
    early is worse than one that lingers, so an undeterminable answer must not
    be allowed to read as "the parent died".
    """
    if not pid or pid <= 0:
        return None
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        try:
            import ctypes

            kernel32 = _win_kernel32()
            access = _WIN_SYNCHRONIZE | _WIN_PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel32.OpenProcess(access, False, int(pid))
            if not handle:
                # Only "no such process" is proof of death. Access-denied and
                # everything else are unknown — a bridge must not quit because
                # it could not open a handle.
                return False if ctypes.get_last_error() == _WIN_ERROR_INVALID_PARAMETER else None
            try:
                status = kernel32.WaitForSingleObject(handle, 0)
                if status == _WIN_WAIT_OBJECT_0:
                    return False  # signalled == exited
                if status == _WIN_WAIT_TIMEOUT:
                    return True
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return None


def parent_has_exited(expected_pid: int, expected_name: str = "",
                      *, getppid: Callable[[], int] = os.getppid,
                      is_alive: Callable[[int], Optional[bool]] = _process_is_alive,
                      name_of: Callable[[int], str] = _process_name) -> bool:
    """Has the Resolve that launched this script gone away?

    `os.getppid() != expected_pid` is the POSIX signal — an orphan is reparented
    to init, so the value changes. **Windows does not reparent.** The parent pid
    is a static field in the process record, so `getppid()` returns the dead
    parent's pid forever and a check written that way can never fire: the bridge
    outlives Resolve, keeps its port, and answers with a dead handle. The next
    session's bridge then cannot bind, and the client sees a timeout against a
    socket that is `LISTENING` — every surface-level check passes (issue #112).

    So liveness is asked directly, and reparenting is kept as the fast path
    where it works. The name check additionally catches pid reuse, which the
    reparent test would misread as "Resolve exited".

    Unknown liveness is never treated as death, per the module's standing rule.
    """
    try:
        if getppid() != expected_pid:
            return True
    except Exception:  # pragma: no cover - defensive
        pass
    alive = is_alive(expected_pid)
    if alive is False:
        return True
    if alive is None:
        return False
    # Pid reuse: the number is alive but now belongs to something else. Only
    # usable when the ORIGINAL name looked like Resolve — otherwise there is no
    # baseline to have drifted from. `_host_model` documents that the parent
    # name is routinely empty or non-matching under the App Store sandbox, where
    # `ps` on another process is blocked; treating that as death would kill the
    # bridge on its first poll, on the exact edition it exists for.
    if expected_name and any(m in expected_name.lower() for m in PARENT_MARKERS):
        current = (name_of(expected_pid) or "").lower()
        if current and not any(marker in current for marker in PARENT_MARKERS):
            return True
    return False


def _parent_changed(expected_pid: int, _expected_name: str = "") -> bool:
    """`parent_has_exited` where orphans are reparented (POSIX).

    An unchanged parent pid is proof there: the number cannot be reused while this
    process still has it as its parent. Asking for the parent's name as well meant
    starting `ps` once a second on macOS for as long as the bridge ran.
    """
    return os.getppid() != expected_pid


def probe_host_model() -> Dict[str, Any]:
    """Report the host model without starting a listener.

    This is the empirical answer to "does a Scripts-menu script run in-process
    or as a child?" — run it from Workspace ▸ Scripts and read the output.
    """
    model = _host_model()
    model["pid"] = os.getpid()
    model["protocol_version"] = PROTOCOL_VERSION
    return model


# ── configuration ────────────────────────────────────────────────────────────


def load_config(path: str) -> Dict[str, Any]:
    """Read bridge.json, refusing a world/group-readable secret."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if os.name != "nt" and mode & 0o077:
            raise BridgeConfigError(f"{path} is group/world accessible; chmod 600 it")
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except BridgeConfigError:
        raise
    except (OSError, ValueError) as exc:
        raise BridgeConfigError(f"cannot read bridge config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise BridgeConfigError("bridge config must be an object")
    if raw.get("host", "127.0.0.1") != "127.0.0.1":
        raise BridgeConfigError("bridge host must be 127.0.0.1 — never a routable interface")
    token = raw.get("token")
    if not isinstance(token, str) or len(token) < 43:
        raise BridgeConfigError("bridge token is missing or too short (need >= 43 chars)")
    port = raw.get("port", 49632)
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        raise BridgeConfigError("bridge port must be 1024..65535")
    skew = raw.get("auth_clock_skew_seconds", 60)
    if not isinstance(skew, int) or isinstance(skew, bool) or not 10 <= skew <= 300:
        raise BridgeConfigError("auth_clock_skew_seconds must be 10..300")
    config = {"host": "127.0.0.1", "port": port, "token": token, "auth_clock_skew_seconds": skew}
    # The installer writes these and tells the user to widen them; dropping them
    # here left both policies at the launcher's home-folder default (#326).
    for key in ("allowed_media_roots", "allowed_output_roots"):
        if key not in raw:
            continue
        roots = raw[key]
        if not isinstance(roots, list) or not all(isinstance(r, str) and r.strip() for r in roots):
            raise BridgeConfigError(f"{key} must be a list of non-empty path strings")
        config[key] = list(roots)
    # Beside the config, because that folder is the one a sandboxed Resolve can reach.
    config["request_log"] = os.path.join(os.path.dirname(os.path.abspath(path)), REQUEST_LOG_NAME)
    return config


def runtime_fingerprint(runtime_root: str) -> str:
    """Identifies the runtime files in a folder; "" when they cannot be read."""
    digest = hashlib.sha256()
    for name in RUNTIME_MODULES:
        try:
            with open(os.path.join(runtime_root, name), "rb") as handle:
                digest.update(handle.read() + b"\0")
        except OSError:
            return ""
    return digest.hexdigest()[:16]


_RUNTIME_ROOT = os.path.dirname(os.path.abspath(__file__))
#: The version this process is running, which the files on disk may have left behind.
LOADED_RUNTIME = runtime_fingerprint(_RUNTIME_ROOT)


def validate_runtime_sources(runtime_root: str) -> list:
    """Problems that would make re-importing the runtime fail. Empty means safe.

    Checked *before* the running listener is asked to stop. A reload that stops
    first and discovers the breakage afterwards leaves no bridge at all — and no
    way to start one without the Scripts menu, which is the situation reload
    exists to avoid. Compiling is not proof the module imports cleanly, so the
    launcher still loads into a throwaway module object and keeps the old one on
    failure; this catches the overwhelmingly common case (a typo) at the point
    where refusing is free.
    """
    problems = []
    for name in RUNTIME_MODULES:
        path = os.path.join(runtime_root, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                source = handle.read()
        except OSError as exc:
            problems.append(f"{name}: cannot be read ({exc})")
            continue
        try:
            compile(source, path, "exec")
        except SyntaxError as exc:
            problems.append(f"{name}: does not compile (line {exc.lineno}: {exc.msg})")
    return problems


# ── authentication ───────────────────────────────────────────────────────────


class NonceCache:
    """One-use nonces, retained past the timestamp window they protect."""

    def __init__(self, skew_seconds: int, *, capacity: int = 8192) -> None:
        self._retention = skew_seconds * _NONCE_RETENTION_FACTOR
        self._capacity = capacity
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._lock = threading.Lock()

    def check_and_add(self, nonce: str, now: float) -> bool:
        """True when the nonce is fresh; False when it has been used."""
        with self._lock:
            cutoff = now - self._retention
            while self._seen:
                oldest, seen_at = next(iter(self._seen.items()))
                if seen_at >= cutoff:
                    break
                self._seen.pop(oldest)
            if nonce in self._seen:
                return False
            self._seen[nonce] = now
            # Capacity eviction is a memory backstop. It can in principle drop a
            # nonce that is still within retention under a flood, so it is set
            # far above any legitimate rate.
            while len(self._seen) > self._capacity:
                self._seen.popitem(last=False)
            return True


def authenticate(
    request: Any, *, token: str, skew_seconds: int, nonces: NonceCache, now: Optional[float] = None
) -> Optional[str]:
    """None when the request is authentic; otherwise a stable error code."""
    now = time.time() if now is None else now
    if not isinstance(request, dict):
        return "invalid_request"
    if request.get("protocol") != PROTOCOL_VERSION:
        return "protocol_mismatch"
    if "token" in request:
        return "unauthorized"  # the secret must never be on the wire
    timestamp = request.get("timestamp")
    nonce = request.get("nonce")
    signature = request.get("signature")
    if (
        not isinstance(timestamp, int)
        or isinstance(timestamp, bool)
        or not isinstance(nonce, str)
        or not _NONCE_RE.match(nonce)
        or not isinstance(signature, str)
        or not _SIGNATURE_RE.match(signature)
    ):
        return "unauthorized"
    if not signature_is_valid(token, request, signature):
        return "unauthorized"
    if abs(now - timestamp) > skew_seconds:
        return "stale_request"
    if not nonces.check_and_add(nonce, now):
        return "replayed_request"
    return None


# ── requests that must not run twice ─────────────────────────────────────────


def _refusal(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


class RequestMemory:
    """Which changing requests were started here, so a repeated one is not run again.

    In memory: the state of each id, and the last few replies, so that a client
    whose connection dropped can still be given its answer. On disk, when `path`
    is usable: one line per id, written before the call runs, so that a restarted
    bridge still refuses it.

    `id` names this memory and travels with every reply. A client sends it along
    when it repeats a request; a bridge with another memory cannot know whether
    the first one ran, and says so rather than running it.
    """

    _HEADER = "memory "

    def __init__(self, path: str = "", *, capacity: int = 8192, replies_kept: int = 16) -> None:
        self.id = os.urandom(8).hex()
        self._capacity = capacity
        self._replies_kept = replies_kept
        self._lock = threading.Lock()
        self._states: "OrderedDict[str, str]" = OrderedDict()
        self._replies: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._path = path
        self._fd: Optional[int] = None
        self._lines = 0
        if path:
            self._load()

    def claim(self, request_id: str, resend_to: Any) -> Optional[Dict[str, Any]]:
        """None when the request is new here and may run; otherwise the answer to it."""
        with self._lock:
            state = self._states.get(request_id)
            if state is None:
                if resend_to is not None and resend_to != self.id:
                    return _refusal("outcome_unknown", (
                        "the bridge restarted and has no record of whether this call ran; it was not repeated"))
                self._states[request_id] = "waiting"
                return None
            reply = self._replies.get(request_id)
            if reply is not None:
                return dict(reply, replayed=True)
            if state in ("waiting", "running"):
                return _refusal("request_in_progress", "this call is still being worked on")
            return _refusal("outcome_unknown", "this call was already started once; it was not repeated")

    def started(self, request_id: str) -> None:
        """Call this right before the request runs: from here on it is never run again."""
        with self._lock:
            self._states[request_id] = "running"
            self._append(request_id)

    def finished(self, request_id: str, reply: Dict[str, Any], *, ran: bool) -> None:
        with self._lock:
            if not ran:
                self._states.pop(request_id, None)
                return
            self._states[request_id] = "done"
            self._replies[request_id] = reply
            while len(self._replies) > self._replies_kept:
                self._replies.popitem(last=False)
            while len(self._states) > self._capacity:
                oldest, state = next(iter(self._states.items()))
                if state != "done":
                    self._states.move_to_end(oldest)
                    continue
                del self._states[oldest]

    def close(self) -> None:
        with self._lock:
            self._close()

    # -- the file -----------------------------------------------------------

    def _open(self, path: str, flags: int) -> int:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        if not no_follow and os.path.islink(path):
            raise OSError("a symbolic link")
        return os.open(path, flags | os.O_CREAT | no_follow | getattr(os, "O_BINARY", 0), 0o600)

    def _close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            lines = []
        if lines and lines[0].startswith(self._HEADER):
            self.id = lines[0][len(self._HEADER):]
            for line in lines[1:][-self._capacity:]:
                self._states[line] = "done"
            self._lines = len(lines)
            if self._lines > 4 * self._capacity:
                self._compact()
        else:
            self._compact()

    def _append(self, request_id: str) -> None:
        if not self._path:
            return
        try:
            if self._lines > 4 * self._capacity:
                self._compact()
            if self._fd is None:
                self._fd = self._open(self._path, os.O_WRONLY | os.O_APPEND)
            os.write(self._fd, (request_id + "\n").encode("ascii"))
            self._lines += 1
        except OSError:
            self._forget_file()

    def _compact(self) -> None:
        """Start the file again with the ids still remembered."""
        fresh = self._path + ".new"
        try:
            self._close()
            if os.path.lexists(fresh):
                os.unlink(fresh)
            fd = self._open(fresh, os.O_WRONLY | os.O_EXCL)
            try:
                with os.fdopen(fd, "wb") as handle:
                    kept = [self._HEADER + self.id] + list(self._states)
                    handle.write(("\n".join(kept) + "\n").encode("utf-8"))
            except BaseException:
                os.unlink(fresh)
                raise
            os.replace(fresh, self._path)
            self._lines = len(kept)
        except OSError:
            self._forget_file()

    def _forget_file(self) -> None:
        """The file cannot be written, so it must not vouch for what runs from now on."""
        path, self._path = self._path, ""
        self.id = os.urandom(8).hex()
        try:
            self._close()
            os.unlink(path)
        except OSError:
            pass


# ── server ───────────────────────────────────────────────────────────────────


class _Handler(socketserver.BaseRequestHandler):
    def setup(self) -> None:
        self._unread = b""

    def handle(self) -> None:
        bridge: "Bridge" = self.server.bridge  # type: ignore[attr-defined]
        try:
            self._serve(bridge)
        except OSError:  # the peer went away, or stop() closed the connection
            pass
        finally:
            bridge.untrack_connection(self.request)

    def _serve(self, bridge: "Bridge") -> None:
        # The first request gets the login bound; later ones arrive on a
        # connection whose previous request authenticated.
        bridge.track_connection(self.request, "login")
        patience = bridge.login_timeout
        while True:
            line = self._read_line(patience)
            if not line:
                return
            if len(line) > MAX_REQUEST_BYTES:
                self._write({"ok": False, "error": {"code": "request_too_large"}}, bridge.login_timeout)
                return
            try:
                request = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                self._write({"ok": False, "error": {"code": "invalid_json"}}, bridge.login_timeout)
                return
            refusal = bridge.authenticate(request)
            if refusal is not None:
                # Still on the login slot and its short write deadline.
                self._write(refusal, bridge.login_timeout)
                return
            if not bridge.acquire_slot():
                self._write({"id": _echoed_id(request), **_refusal(
                    "too_many_connections", "the bridge is serving too many requests; this one did not run")}, bridge.login_timeout)
                return
            try:
                if not bridge.move_connection(self.request, "busy"):
                    return  # closed to make room; this request has not run
                with bridge.serving():
                    reply = dict(bridge.perform(request, peer_gone=self._peer_gone))
                    error_code = (reply.get("error") or {}).get("code")
                    keep = error_code not in _CLOSE_AFTER_CODES and bridge.stop_mode is None
                    if keep:
                        reply["keep_alive"] = True
                    self._write(reply, OPERATION_TIMEOUT_S)
            finally:
                bridge.release_slot()
            if not keep:
                return
            bridge.track_connection(self.request, "idle")
            patience = KEEPALIVE_IDLE_S

    def _read_line(self, seconds: float) -> Optional[bytes]:
        """One request line within `seconds` in total, however slowly it arrives.

        None when it did not arrive, or the peer closed. A socket timeout alone is
        not a limit: it starts again with every byte received.
        """
        deadline = time.monotonic() + seconds
        pieces, size = [], 0
        data = self._unread
        while True:
            end = data.find(b"\n") + 1
            if end:
                pieces.append(data[:end])
                self._unread = data[end:]
                return b"".join(pieces)
            pieces.append(data)
            size += len(data)
            if size > MAX_REQUEST_BYTES:
                return b"".join(pieces)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.request.settimeout(remaining)
            data = self.request.recv(65536)
            if not data:
                return None

    def _peer_gone(self) -> bool:
        """Has the client hung up? Asked after a request had to wait for its turn."""
        try:
            self.request.settimeout(0)
            return not self.request.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return False
        except OSError:
            return True

    def _write(self, payload: Dict[str, Any], seconds: float) -> None:
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(data) >= MAX_REPLY_BYTES:
            data = json.dumps({"id": payload.get("id"), "memory": payload.get("memory"), **_refusal(
                "reply_too_large", "the call ran, but its answer is too large to send over the bridge")},
            ).encode("utf-8")
        self.request.settimeout(seconds)
        self.request.sendall(data + b"\n")


def _queue_limit(request: Dict[str, Any]) -> float:
    """Seconds this request may wait for its turn."""
    limit = request.get("queue_limit")
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 <= limit <= MAX_QUEUE_LIMIT_S:
        return QUEUE_LIMIT_S
    return float(limit)


class _Server(socketserver.ThreadingTCPServer):
    # On POSIX SO_REUSEADDR only lets a restart rebind past TIME_WAIT. On
    # Windows it lets a second socket share a live port, so a stale bridge and a
    # new one could both listen and the orphan check in `start` never fired
    # (#278). There the port is claimed exclusively instead.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    #: Room for a burst of connections; the default of 5 turns a client away.
    request_queue_size = 64
    address_family = socket.AF_INET

    def __init__(self, address: Tuple[str, int], bridge: "Bridge") -> None:
        self.bridge = bridge
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _hang_up(sock: Any) -> None:
    """Wake the handler that reads this connection; it closes the socket itself."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _echoed_id(request: Any) -> Optional[str]:
    """The request's id for the reply, unless it is not an id: anybody may have sent it."""
    request_id = request.get("id") if isinstance(request, dict) else None
    return request_id if isinstance(request_id, str) and len(request_id) <= 128 else None


class _InFlight:
    """`with bridge.serving():` — a class, not contextlib: the bridge imports only
    what Resolve's embedded interpreter is known to carry."""

    def __init__(self, bridge: "Bridge") -> None:
        self._bridge = bridge

    def __enter__(self) -> None:
        self._bridge._in_flight_delta(1)

    def __exit__(self, *exc: Any) -> None:
        self._bridge._in_flight_delta(-1)


class Bridge:
    """Owns the listener, the nonce cache, and the serialised operation lock."""

    def __init__(self, resolve: Any, config: Dict[str, Any], dispatch: Callable[[str, Dict[str, Any]], Any]) -> None:
        self.resolve = resolve
        self.config = config
        self._dispatch = dispatch
        self._nonces = NonceCache(config["auth_clock_skew_seconds"])
        # Resolve's API is not thread-safe; the listener is threaded. Every
        # native call is serialised behind this, matching the server-side
        # bridge-lock discipline.
        self._operation_lock = threading.RLock()
        self.login_timeout = PREAUTH_READ_TIMEOUT_S
        self._memory = RequestMemory()
        #: (what Resolve is working on, since when), for `health`.
        self._running: Optional[Tuple[str, float]] = None
        #: Set by the launcher when a reload could not load the new runtime.
        self.reload_error: Optional[str] = None
        self._slots = threading.Semaphore(MAX_CONCURRENT_CONNECTIONS)
        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._stop_mode: Optional[str] = None
        # Requests in flight, for `_drain`. Connection slots can no longer
        # answer that: a kept-alive connection holds its slot while idle.
        self._in_flight = 0
        self._in_flight_cond = threading.Condition()
        #: Every open connection, oldest first, by what it is doing.
        self._connections: Dict[str, "OrderedDict[Any, None]"] = {
            "login": OrderedDict(), "idle": OrderedDict(), "busy": OrderedDict()}
        self._connections_lock = threading.Lock()

    def acquire_slot(self) -> bool:
        return self._slots.acquire(blocking=False)

    def track_connection(self, sock: Any, group: str) -> None:
        """Put a connection in `group`, and close the oldest one when that is full."""
        limit = {"login": MAX_LOGIN_CONNECTIONS, "idle": MAX_IDLE_CONNECTIONS}.get(group)
        with self._connections_lock:
            for members in self._connections.values():
                members.pop(sock, None)
            members = self._connections[group]
            members[sock] = None
            if limit is not None and len(members) > limit:
                _hang_up(members.popitem(last=False)[0])

    def move_connection(self, sock: Any, group: str) -> bool:
        """Like `track_connection`, but False for a connection closed to make room."""
        with self._connections_lock:
            if not any(sock in members for members in self._connections.values()):
                return False
            for members in self._connections.values():
                members.pop(sock, None)
            self._connections[group][sock] = None
            return True

    def untrack_connection(self, sock: Any) -> None:
        with self._connections_lock:
            for members in self._connections.values():
                members.pop(sock, None)

    def _close_connections(self) -> None:
        """Wake idle kept-alive handlers so their threads end and the port frees."""
        with self._connections_lock:
            connections = [sock for members in self._connections.values() for sock in members]
        for sock in connections:
            _hang_up(sock)

    def serving(self) -> "_InFlight":
        """Count one request (processing and reply write) as in flight."""
        return _InFlight(self)

    def _in_flight_delta(self, delta: int) -> None:
        with self._in_flight_cond:
            self._in_flight += delta
            self._in_flight_cond.notify_all()

    def release_slot(self) -> None:
        try:
            self._slots.release()
        except ValueError:  # pragma: no cover - defensive
            pass

    def process(self, request: Any) -> Dict[str, Any]:
        return self.authenticate(request) or self.perform(request)

    def authenticate(self, request: Any) -> Optional[Dict[str, Any]]:
        """None when the request is authentic, otherwise the refusal to send back."""
        error = authenticate(
            request,
            token=self.config["token"],
            skew_seconds=self.config["auth_clock_skew_seconds"],
            nonces=self._nonces,
        )
        return {"id": _echoed_id(request), "ok": False, "error": {"code": error}} if error else None

    def perform(self, request: Dict[str, Any], peer_gone: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
        """Run one authentic request and return its reply."""
        request_id = _echoed_id(request)
        operation = request.get("operation")
        arguments = request.get("arguments") or {}
        remember = request.get("remember") is True
        if not isinstance(operation, str) or not isinstance(arguments, dict) \
                or (remember and not (request_id and _REQUEST_ID_RE.match(request_id))):
            return {"id": request_id, "ok": False, "error": {"code": "invalid_request"}}
        if not remember:
            reply, _ran = self._take_turn(operation, arguments, request, peer_gone, None)
        else:
            reply = self._memory.claim(request_id, request.get("resend_to"))
            if reply is None:
                reply, ran = {}, True
                try:
                    reply, ran = self._take_turn(operation, arguments, request, peer_gone, request_id)
                finally:
                    self._memory.finished(request_id, reply, ran=ran)
        return {"id": request_id, "memory": self._memory.id, **reply}

    def _take_turn(self, operation: str, arguments: Dict[str, Any], request: Dict[str, Any],
                   peer_gone: Callable[[], bool], remembered_id: Optional[str]) -> Tuple[Dict[str, Any], bool]:
        """(reply without its id, did the operation run). One native call at a time."""
        if operation == "shutdown":
            # It only raises a flag, and it is the way out when a call never returns.
            return self._run(operation, arguments), True
        waited = not self._operation_lock.acquire(blocking=False)
        if waited:
            busy_health = getattr(self._dispatch, "busy_health", None) if operation == "health" else None
            limit = HEALTH_WAIT_S if busy_health else _queue_limit(request)
            if not self._operation_lock.acquire(timeout=limit):
                activity = self._activity()
                if busy_health:
                    return {"ok": True, "result": self._bridge_facts(operation, {**busy_health(), **activity})}, True
                running = activity.get("running") or {}
                return _refusal("bridge_busy", (
                    f"Resolve is still working on {running.get('call', 'another call')} "
                    f"({running.get('seconds', 0)}s so far); this call waited {limit:g}s and did not run")), False
        try:
            if self._stop_mode is not None and operation != "health":
                # After a reload the next runtime has its own lock, so nothing may
                # start here any more.
                return _refusal("bridge_stopping", "the bridge is stopping; this call did not run"), False
            if waited and peer_gone():
                return _refusal("client_gone", "the client stopped waiting; this call did not run"), False
            if remembered_id:
                self._memory.started(remembered_id)
            name = arguments.get("method") if operation == "call" else None
            self._running = (str(name or operation)[:80], time.monotonic())
            try:
                return self._run(operation, arguments), True
            finally:
                self._running = None
        finally:
            self._operation_lock.release()

    def _activity(self) -> Dict[str, Any]:
        running = self._running
        if running is None:
            return {"busy": True}
        return {"busy": True, "running": {"call": running[0], "seconds": round(time.monotonic() - running[1], 1)}}

    def _bridge_facts(self, operation: str, result: Any) -> Any:
        """Add what only the transport knows: which version of the runtime this is."""
        if not isinstance(result, dict):
            return result
        if operation == "health":
            result = {**result, "runtime": LOADED_RUNTIME}
            if self.reload_error:
                result["reload_error"] = self.reload_error
        elif operation == "reload":
            # What the next session has to report for the reload to have worked.
            result = {**result, "runtime": runtime_fingerprint(_RUNTIME_ROOT)}
        return result

    def _run(self, operation: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            result = self._bridge_facts(operation, self._dispatch(operation, arguments))
        except Exception as exc:
            # The surface chooses stable codes — `stale_handle` tells a client to
            # re-fetch, `ambiguous_locator` tells it to disambiguate, and so on.
            # Collapsing them all to `operation_failed` here would strip exactly
            # the information they exist to carry, leaving the client one
            # undifferentiated failure and a string to pattern-match. Read by
            # attribute rather than by import: the transport must not depend on
            # the surface module, and anything raising a str `code` qualifies.
            code = getattr(exc, "code", None)
            details = getattr(exc, "details", None)
            error = {
                "code": code if isinstance(code, str) and code else "operation_failed",
                "message": str(exc)[:300],
            }
            if isinstance(details, dict) and details:
                try:
                    json.dumps(details)
                except (TypeError, ValueError):
                    pass  # a detail we cannot send must not cost the whole reply
                else:
                    error["details"] = details
            return {"ok": False, "error": error}
        return {"ok": True, "result": result}

    def request_stop(self, mode: str = "exit") -> str:
        """Ask `serve()` to come back. Returns without waiting, on purpose.

        The caller is inside a request handler: stopping the listener here would
        tear down the socket the reply still has to travel over. Setting a flag
        lets `process()` finish normally and `serve()` do the teardown after it
        has drained.
        """
        if mode not in STOP_MODES:
            raise ValueError(f"stop mode must be one of {list(STOP_MODES)}")
        self._stop_mode = mode
        self._stop_event.set()
        return mode

    @property
    def stop_mode(self) -> Optional[str]:
        return self._stop_mode

    def _drain(self, timeout: float) -> bool:
        """Wait until no request is in flight, so replies are already on the wire.

        A request counts as in flight from processing through its reply write
        (a `sendall`, not a buffer). Zero in
        flight therefore means every reply has been sent — deterministic, where
        a fixed grace period would only be probable. Connection slots used to
        answer this, but a kept-alive connection holds its slot while idle.
        """
        deadline = time.monotonic() + timeout
        with self._in_flight_cond:
            while self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._in_flight_cond.wait(remaining)
        return True

    def start(self) -> "Bridge":
        host, port = self.config["host"], self.config["port"]
        try:
            self._server = _Server((host, port), self)
        except OSError as exc:
            # An orphaned bridge from a previous session is the likely cause,
            # and a bare "address already in use" sends people looking at
            # firewalls. Say what is actually holding the port and how to clear
            # it — the alternative is a LISTENING socket answering with a dead
            # Resolve handle, which reads as a broken install (issue #112).
            raise BridgeConfigError(
                f"cannot listen on {host}:{port} — {exc}. Another bridge is probably still "
                "running from an earlier Resolve session. Ask it to stop (send the `shutdown` "
                "operation, or `resolve_bridge_client.connect(require_enabled=False).bridge_shutdown()`), or "
                "end the stale process: Windows `Get-NetTCPConnection -LocalPort "
                f"{port} | Select-Object OwningProcess` then `Stop-Process -Id <pid>`; "
                f"macOS/Linux `lsof -ti tcp:{port} | xargs kill`."
            ) from exc
        # Only now: the port is ours, so no other bridge is writing this file.
        self._memory = RequestMemory(str(self.config.get("request_log") or ""))
        self._thread = threading.Thread(target=self._server.serve_forever, name="ResolveBridge", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self._close_connections()
        self._memory.close()
        self._thread = None

    @property
    def port(self) -> int:
        return self._server.server_address[1] if self._server else self.config["port"]

    def _listener_is_live(self) -> bool:
        """Is the socket still open, not merely: is the thread still running?

        `serve_forever()` keeps a thread alive, so `is_alive()` answers a
        narrower question than it appears to. A bridge was reported lingering
        with nothing listening on its port while its serve loop kept polling
        (issue #112) — that combination is unexplained, but a process still
        running with no listener is useless either way, so the exit condition
        asks about the socket directly rather than inferring it from the thread.
        """
        server = self._server
        if server is None:
            return False
        try:
            return server.fileno() >= 0
        except Exception:
            return False

    def serve(self, *, poll_seconds: float = 1.0, host_model: Optional[Dict[str, Any]] = None,
              parent_exited: Optional[Callable[[int, str], bool]] = None) -> Dict[str, Any]:
        """Start, then block or return according to the detected host model.

        Returns immediately in-process (the caller keeps a reference alive);
        blocks until Resolve exits, or until a client asks it to stop, as a child
        process. Either choice made wrongly is fatal, which is why the detection
        is explicit and reported.

        The returned dict carries `stop_reason`, which is how the launcher knows
        whether to exit or to re-import the runtime and serve again.
        """
        model = dict(host_model or _host_model())
        self.start()
        if not model["blocking_required"]:
            model["stop_reason"] = None
            return model
        expected_parent = model["parent_pid"]
        expected_name = model.get("parent_name") or ""
        # Injectable so the Windows branch is testable off Windows — the bug
        # this replaced was invisible on the maintainer's platform.
        host_exited = parent_exited or (parent_has_exited if os.name == "nt" else _parent_changed)
        reason = "resolve_exited"
        try:
            while True:
                if self._stop_event.is_set():
                    reason = self._stop_mode or "exit"
                    break
                if self._thread is None or not self._thread.is_alive() or not self._listener_is_live():
                    reason = "listener_died"
                    break
                if host_exited(expected_parent, expected_name):
                    break
                # Waiting on the event rather than joining the thread makes a
                # requested stop immediate instead of up to `poll_seconds` late.
                self._stop_event.wait(poll_seconds)
            if self._stop_event.is_set():
                self._drain(STOP_DRAIN_TIMEOUT_S)
        finally:
            self.stop()
        model["stop_reason"] = reason
        return model
