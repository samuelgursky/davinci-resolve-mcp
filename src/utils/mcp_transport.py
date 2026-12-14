"""Networked transport for the MCP server (opt-in via --transport).

stdio remains the default. The `sse` and `streamable-http` modes bind to
loopback (127.0.0.1) by default and REQUIRE a bearer token on every request, so
turning networking on never silently exposes Resolve. The token comes from
``$DAVINCI_MCP_TOKEN`` or is generated at startup. A small state file (0600,
under the per-user private state dir — never a shared tempdir) lets the control
panel show the live connection URL + token; that file is the only place a
generated token is written. It is never logged: the server's root logger
appends to ``logs/server.log`` with the default file mode and never truncates
it, so a logged token would outlive the session in a file the state file's
0600 was chosen to avoid. An interactive operator sees it once on stderr.

Security posture:
- Default host is loopback; a non-loopback bind logs a loud warning.
- DNS-rebinding protection follows the bind host (see
  ``transport_security_for``); a loopback-only allowlist on a LAN bind
  answered every request with 421 until v4.7.4 (issue #241).
- Every HTTP request must carry ``Authorization: Bearer <token>`` (constant-time
  compared); otherwise 401.
- stdio (the default transport) is unaffected by anything here.
"""
import json
import logging
import os
import secrets
import sys
import time

from src.utils.private_state import private_state_dir, write_private_json
from src.utils.proc import process_identity, windows_pid_alive

logger = logging.getLogger("davinci-resolve-mcp")


def _state_path() -> str:
    return os.path.join(private_state_dir(), "mcp_transport.json")


# Resolved lazily so DAVINCI_RESOLVE_MCP_STATE_DIR set by a test harness is honored.
TRANSPORT_STATE_PATH = _state_path()
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
#: Binds that listen on every interface. A client never sends one of these as
#: its Host header, so an allowlist cannot be derived from the bind address.
WILDCARD_HOSTS = {"0.0.0.0", "::", ""}
ALLOWED_HOSTS_ENV = "DAVINCI_MCP_ALLOWED_HOSTS"


def _host_pattern(name: str) -> str:
    """`Host`-header pattern for one name: any port, IPv6 literals bracketed."""
    name = name.strip()
    if ":" in name and not name.startswith("["):
        name = f"[{name}]"
    return f"{name}:*"


def extra_allowed_hosts(env=None):
    """Names from $DAVINCI_MCP_ALLOWED_HOSTS (comma-separated), stripped, deduped."""
    raw = (env if env is not None else os.environ).get(ALLOWED_HOSTS_ENV, "")
    seen, out = set(), []
    for name in raw.split(","):
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def transport_security_for(host, extra_hosts=()):
    """The DNS-rebinding allowlist the transport should run with for `host`.

    Returns None for a loopback bind: the SDK already pins the allowlist to
    loopback when FastMCP is built without a host, and that is correct there.

    Everything else exists because of issue #241. `src/server.py` builds
    `FastMCP(...)` without a host, so the SDK (1.30.0,
    `mcp/server/fastmcp/server.py`) auto-enables DNS-rebinding protection with
    `allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"]`. `run_networked`
    then set `settings.host` to the LAN address but never touched
    `settings.transport_security`, and `streamable_http_app()` / `sse_app()`
    hand that loopback-only allowlist to the transport middleware. Every request
    to the LAN address therefore answered **421 Misdirected Request** — after the
    bearer check, so a wrong token still got 401 and the bind looked healthy.
    A non-loopback bind could never serve anyone.

    - Specific non-loopback host: protection stays ON; the allowlist is the bind
      host, the loopback names, and any extra names from
      `$DAVINCI_MCP_ALLOWED_HOSTS` (for clients that reach the box by a DNS name
      rather than the bound address).
    - Wildcard bind (`0.0.0.0` / `::`): a client never sends the wildcard as its
      Host, so with no extra names there is nothing to allow. Protection is then
      turned OFF with a warning — the bearer token remains on every request, and
      a rebinding page does not hold it. Set `$DAVINCI_MCP_ALLOWED_HOSTS` to keep
      the protection on for a wildcard bind.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    if host in LOOPBACK_HOSTS:
        return None
    names = []
    if host not in WILDCARD_HOSTS:
        names.append(host)
    names.extend(n for n in extra_hosts if n not in names)
    if not names:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    names.extend(sorted(LOOPBACK_HOSTS))
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[_host_pattern(n) for n in names],
        allowed_origins=[f"http://{_host_pattern(n)}" for n in names],
    )


def resolve_token():
    """Return (token, was_generated). Honors $DAVINCI_MCP_TOKEN."""
    tok = os.environ.get("DAVINCI_MCP_TOKEN")
    if tok:
        return tok, False
    return secrets.token_urlsafe(32), True


def _auth_middleware_cls(token):
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    expected = f"Bearer {token}".encode("utf-8")

    class BearerAuth(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            provided = request.headers.get("authorization", "")
            if not secrets.compare_digest(
                provided.encode("utf-8", "surrogatepass"), expected
            ):
                return JSONResponse(
                    {"error": "unauthorized: Authorization: Bearer <token> required"},
                    status_code=401,
                )
            return await call_next(request)

    return BearerAuth


def write_transport_state(transport, host, port, token):
    # Start time and command line let the control panel's stop button check that
    # the recorded pid is still this server before it signals it.
    identity = process_identity(os.getpid()) or {}
    try:
        write_private_json(TRANSPORT_STATE_PATH, {
            "transport": transport,
            "host": host,
            "port": port,
            "url": f"http://{host}:{port}",
            "token": token,
            "loopback": host in LOOPBACK_HOSTS,
            "pid": os.getpid(),
            "process_start": identity.get("start"),
            "process_command": identity.get("command"),
            "started_at": time.time(),
        })
    except OSError as exc:
        logger.warning("could not write transport state: %s", exc)


def clear_transport_state(pid=None):
    """Remove the state file. With `pid`, only if the file still names that pid.

    A server clears its own record at shutdown. Two networked servers can run at
    once (different ports); without the pid check the first to stop deleted the
    record of the one still running, and the control panel lost its URL and token.
    """
    if pid is not None:
        try:
            with open(TRANSPORT_STATE_PATH, encoding="utf-8") as fh:
                recorded = json.load(fh).get("pid")
        except (OSError, ValueError, AttributeError):
            return
        if recorded != pid:
            return
    try:
        os.remove(TRANSPORT_STATE_PATH)
    except OSError:
        pass


def read_transport_state():
    """Return the live transport state dict, or None if no networked instance.

    Treats a state file whose pid is no longer alive as stale (returns None).
    """
    try:
        with open(TRANSPORT_STATE_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    pid = state.get("pid")
    if isinstance(pid, int):
        if os.name == "nt":
            # os.kill(pid, 0) is TerminateProcess on Windows, not a probe: the
            # state file normally names the running server itself.
            if windows_pid_alive(pid) is not True:
                return None
            return state
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return None
    return state


def _stderr_is_interactive() -> bool:
    """True only when stderr is a terminal a person is looking at."""
    try:
        return bool(sys.stderr and sys.stderr.isatty())
    except (AttributeError, ValueError):
        return False


TRANSPORTS = ("stdio", "sse", "streamable-http")


class TransportArgsError(ValueError):
    """A --transport/--host/--port argument the server cannot start with."""


def _take_flag(argv, flag):
    """Pop `flag VALUE` or `flag=VALUE` from argv; return VALUE or None."""
    for i, arg in enumerate(argv):
        if arg == flag:
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                raise TransportArgsError(f"{flag} needs a value")
            value = argv[i + 1]
            del argv[i:i + 2]
            return value
        if arg.startswith(flag + "="):
            del argv[i]
            return arg.split("=", 1)[1]
    return None


def parse_transport_args(argv):
    """Read --transport, --host and --port out of argv (edited in place).

    Returns (transport, host, port); host and port are None when not given, and
    run_networked then falls back to $DAVINCI_MCP_HOST / $DAVINCI_MCP_PORT and the
    loopback default. --host/--port without a networked transport is an error:
    stdio has no address, and silently ignoring them would leave someone
    believing they had moved a server that never listened.
    """
    transport = _take_flag(argv, "--transport") or "stdio"
    host = _take_flag(argv, "--host")
    port_raw = _take_flag(argv, "--port")
    if transport not in TRANSPORTS:
        raise TransportArgsError(
            f"Unknown --transport {transport!r}; use {'|'.join(TRANSPORTS)}")
    port = None
    if port_raw is not None:
        try:
            port = int(port_raw)
        except ValueError:
            raise TransportArgsError(f"--port must be a number, not {port_raw!r}") from None
        if not 0 < port < 65536:
            raise TransportArgsError(f"--port {port} is out of range (1-65535)")
    if transport == "stdio" and (host is not None or port is not None):
        raise TransportArgsError(
            "--host/--port apply only to --transport streamable-http or sse")
    return transport, host, port


def _warn_if_other_instance_recorded():
    other = read_transport_state()
    if other and other.get("pid") != os.getpid():
        logger.warning(
            "Another networked MCP server is already running (pid %s, %s). This "
            "one replaces it in %s, so the control panel will show this server; "
            "the other keeps serving its clients.",
            other.get("pid"), other.get("url"), TRANSPORT_STATE_PATH,
        )


def _exit_cleanly_on_sigterm():
    """Make SIGTERM unwind through run_networked's `finally`. Returns an undo.

    uvicorn catches SIGTERM, shuts down gracefully, then restores the handler it
    found and re-raises the signal. With the default handler that kills the
    process inside uvicorn, so the `finally` never ran and the state file,
    bearer token included, stayed on disk after every SIGTERM. The control
    panel's stop button sends SIGTERM and deleted the file itself, which hid
    this. Raising SystemExit from the handler uvicorn restores lets the cleanup
    run. Only the main thread may set signal handlers; elsewhere this does nothing.
    """
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    try:
        previous = signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    except (ValueError, OSError, AttributeError):
        return lambda: None

    def restore():
        try:
            signal.signal(signal.SIGTERM, previous)
        except (ValueError, OSError, TypeError):
            pass
    return restore


def _serve(app, host, port, on_started):
    """`uvicorn.run`, plus a call once the server is listening.

    A port already in use ends in SystemExit without the call.
    """
    import uvicorn

    class _Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                on_started()

    server = _Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(3)  # what uvicorn.run exits with when the app does not start


def run_networked(mcp, transport, host=None, port=None):
    """Serve `mcp` over an authenticated HTTP transport ('sse'|'streamable-http')."""
    host = host or os.environ.get("DAVINCI_MCP_HOST") or mcp.settings.host or "127.0.0.1"
    port = int(port or os.environ.get("DAVINCI_MCP_PORT") or mcp.settings.port or 8000)
    mcp.settings.host = host
    mcp.settings.port = port
    token, generated = resolve_token()

    # Must happen BEFORE the app is built: sse_app()/streamable_http_app() read
    # settings.transport_security once, when they construct the middleware.
    extra = extra_allowed_hosts()
    security = transport_security_for(host, extra)
    if security is not None:
        mcp.settings.transport_security = security
        if security.enable_dns_rebinding_protection:
            logger.info("MCP transport Host allowlist: %s",
                        ", ".join(security.allowed_hosts))
        else:
            logger.warning(
                "SECURITY: MCP transport bound to %r with no %s set — a client "
                "never sends the wildcard as its Host header, so DNS-rebinding "
                "protection is OFF for this bind (the bearer token still gates "
                "every request). Set %s to the names clients will use to keep "
                "it on.", host, ALLOWED_HOSTS_ENV, ALLOWED_HOSTS_ENV,
            )

    app = mcp.sse_app() if transport == "sse" else mcp.streamable_http_app()
    app.add_middleware(_auth_middleware_cls(token))

    if host not in LOOPBACK_HOSTS:
        logger.warning(
            "SECURITY: MCP %s transport bound to NON-loopback host %r — Resolve "
            "control is exposed on the network. Ensure this is intended.",
            transport, host,
        )
    logger.info("MCP %s transport: http://%s:%s (bearer token required)",
                transport, host, port)
    if generated:
        # The token is the transport's only access control. Log WHERE it is,
        # never WHAT it is: this record propagates to the root logger, which
        # src/server.py points at logs/server.log — default file mode, appended
        # forever, no cleanup in our finally: — whereas the state file is 0600
        # and cleared at shutdown. The console gets the value only when a person
        # is watching it (a TTY); a redirected stderr is just another file.
        logger.info(
            "Generated a bearer token; it is recorded in %s (0600). "
            "Set $DAVINCI_MCP_TOKEN to pin your own.",
            TRANSPORT_STATE_PATH,
        )
        if _stderr_is_interactive():
            print(f"davinci-resolve-mcp: bearer token for this session: {token}",
                  file=sys.stderr, flush=True)

    def record():
        # Only once the port is ours: a start that fails must leave the record of
        # the server already running there, or its clients lose the token.
        _warn_if_other_instance_recorded()
        write_transport_state(transport, host, port, token)

    restore_sigterm = _exit_cleanly_on_sigterm()
    try:
        _serve(app, host, port, record)
    finally:
        clear_transport_state(pid=os.getpid())
        restore_sigterm()
