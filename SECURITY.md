# Security Policy

## Supported Use

`davinci-resolve-mcp` is a local stdio MCP server for controlling DaVinci
Resolve Studio through the official Resolve Scripting API. It is intended to run
under the same local user account that operates Resolve.

The default stdio server does not expose a network listener, remote shell, or
multi-user authentication surface. Access control is delegated to the MCP client
that launches the stdio process and to the local operating-system user session.

Two opt-in surfaces DO open local HTTP listeners, and both are hardened the same
way:

- **The control panel** (`resolve_control action=open_control_panel`,
  `python -m src.control_panel`) — a single-user browser UI on
  `127.0.0.1:8765` by default.
- **The networked MCP transport** (`--transport sse|streamable-http`) — a
  second MCP instance for remote clients, on `127.0.0.1:8000` by default.

Their posture:

- **Loopback only.** The panel refuses any bind host other than
  `127.0.0.1` / `localhost` / `::1` — the bind address is not a tool parameter
  an AI can widen. The transport defaults to loopback and logs a loud warning
  if `DAVINCI_MCP_HOST` points elsewhere. On a non-loopback bind its
  DNS-rebinding allowlist is the bind host plus loopback, extended by
  `DAVINCI_MCP_ALLOWED_HOSTS` (comma-separated names clients will use); on a
  wildcard bind (`0.0.0.0` / `::`) with that variable unset the Host check is
  off and the bearer token is the only gate, and the log says so.
- **Bearer token on every request.** Each panel launch generates a fresh
  `secrets.token_urlsafe(32)` token, passed to the child via environment (not
  argv) and delivered to the browser in the URL fragment (`#token=…`), which
  never reaches the server or its logs. Every route except the static shell at
  `/` returns 401 without it (`Authorization: Bearer …`). Images cannot send
  that header, so the page also gets an HttpOnly, `SameSite=Strict` cookie. A
  browser sends a cookie to every port of the same host, so this one is not the
  token, cannot be turned into it, and opens only the image routes. The launcher
  hands out the URL only after the panel has proved it holds this launch's
  token, and never sends the token to a port to find out what is there. The
  transport requires `Authorization: Bearer <token>` on every request.
- **DNS-rebinding and CSRF guards.** The panel rejects any request whose
  `Host` header is not a loopback host, any request carrying a non-loopback
  `Origin`, and any `POST` that is not `Content-Type: application/json`. It
  never answers a CORS preflight, so no third-party page can call it.
- **Analysis data cannot run as page code.** The panel escapes every value it
  puts into markup, and a test fails on any template that does not. The page's
  Content-Security-Policy allows only its own script, by hash, with no inline
  handlers, and lets it talk only to the panel.
- **Browsing is read-only.** The Conform QC browser opens a lineage database
  read-only, works on a temporary copy, and only accepts files inside the
  analysis folder or a folder named in `DAVINCI_PANEL_LINEAGE_DIRS`.
- **Secrets on disk are private.** The panel's pidfile (token + pid + URL) and
  the transport's state file (token + URL) live under
  `~/.davinci-resolve-mcp/` (0700) and are private (0600) before anything is
  written to them — never in a shared temp directory or `~/Documents`. Those
  are the only on-disk copies: neither token is ever written to
  `logs/server.log`, which the server appends to with the default file mode and
  never clears. The transport logs the state file's path, not the token, and
  echoes a generated token only to an interactive stderr. The panel's own log, `.control_panel.log` in the analysis folder, is
  0600 and does not hold the token. A panel started by hand with `--no-open`
  prints its URL, token included, because that line is the only way to reach it.
  On Windows, file modes do not apply. The two state files are limited to the
  current user with `icacls` before they get any content; if that fails, the
  server logs a warning and they keep the permissions of the user's home folder.
  The panel log and the lock files keep the permissions of their folder.

If you find a route that can be reached without the token, or a way to satisfy
the Host/Origin checks from a non-loopback page, that is a security bug — please
report it (see below).

One opt-in surface opens no listener but does accept requests from outside
Resolve: the **free-21.1 Lua mailbox bridge**
(`install_resolve_bridge.py --lua-bridge`, unsupported tier, off by default).
A Lua loop started by the user in Resolve's Console reads request files from
`~/.davinci-resolve-mcp/lua-bridge/`, which the installer restricts to the
current user (an explicit `icacls` ACL with inheritance removed and files
already inside reset to it, or mode 0700) and the client re-checks, folder and
files, before every connect. A request file is compiled as
text only and runs only after its bytecode is shown to be a single table of
literals (no call, method, global, loop or function can pass), then with an
empty environment; its contents are canonical JSON
signed with HMAC-SHA256 (skew window, one-use nonces), verified before they are
parsed, and can only name one of a fixed set of read-only operations. No
request can carry code. Replies are signed. Each reply file also holds a copy
of the user's Fusion preferences, so the client deletes its request and reply
files when the call ends; a reply that arrives after its caller timed out is
removed by the next call or `status`, and files a killed client left go on a
later call (at once from an earlier loop session, otherwise after two minutes).
The heartbeat file, another such copy, stays in the private mailbox until
`--remove-lua-bridge` deletes it. A key rotation retires the old key's
`key-<id>` file, so a loop still holding the old key stops when it next looks.
Details:
[docs/reference/free-211-lua-bridge.md](docs/reference/free-211-lua-bridge.md).
A way to make that loop run anything other than its named operations is a
security bug.

## Operational Boundaries

- Keep Resolve external scripting set to **Local** unless you have a separate,
  intentional remote-control deployment plan.
- Treat the MCP client as the user-confirmation boundary. Clients should ask for
  confirmation before destructive or high-impact actions such as quitting
  Resolve, deleting projects, replacing clips, relinking media, deleting markers,
  changing render/project settings, or installing/removing scripts, Fuses, DCTLs,
  and presets.
- Guards are switched off by the operator only. Through MCP, `setup` can turn
  on `destructive.safe_mode`, the confirm token and the audit and operation logs,
  but it cannot turn any of them off or switch updates to `auto`. To lower
  them, edit the preferences file or use the installer. A single HIGH-risk call
  can still pass `allow_risky_operation: true`, which the client shows the user
  as part of that call.
- The audit and operation logs record caller params. A log path set through
  `setup` or the preferences file must be a `.jsonl` or `.log` file under the
  server's `logs/` directory or the system temp directory, and the server will
  not follow a symlink there. To log elsewhere, the operator sets
  `RESOLVE_MCP_AUDIT_LOG_FILE` or `RESOLVE_MCP_OPERATION_LOG_FILE`.
- Both servers write a caller-named output only inside an output folder: the
  user's Documents, Movies, Videos, Desktop and Downloads, the system temp
  directory, `/tmp` and the `outputs` folder of the analysis root. The operator
  changes that list with `DAVINCI_RESOLVE_MCP_OUTPUT_DIR` in the server's
  environment, never through a tool argument. The variable replaces the list; the
  word `default` in it stands for the folders above. The advanced server also
  reads `RESOLVE_ADVANCED_OUTPUT_DIR`, which wins there when it is set. A caller's
  `analysis_root` follows the same rule, or is the default or preferred one.
- Inside those folders, hidden names, PowerShell profile folders and per-user
  application folders are still refused, and so are a symlink, a file the same
  call reads, and an existing file without `overwrite: true`. The advanced server's
  `pipeline` `dbPath` must be inside its output root, and an existing file is opened only
  if it already holds the pipeline's tables.
- Source media is immutable by default. This server must not modify, transcode,
  proxy, relink, replace, or create derivatives of source media unless the user
  explicitly asks for that exact operation.
- Analysis outputs belong in sidecar files, session scratch space, or the
  configured `davinci-resolve-mcp-analysis` project root.

## Tool Metadata

Tools use MCP `ToolAnnotations` where supported:

- `readOnlyHint` for probe/list/get operations.
- `destructiveHint` for operations that overwrite, delete, relink, replace,
  change project state, or can otherwise cause meaningful workflow impact.
- `idempotentHint` for repeatable state changes such as page switching.
- `openWorldHint` for operations that touch filesystem paths, media, render
  output, scripts, Fuses, DCTLs, presets, or other external resources.

Compound tools group multiple actions behind an `action` parameter, so their
annotation is conservative when any action in the group can mutate state.

## Reporting Vulnerabilities

Please report security issues privately by opening a GitHub security advisory or
emailing the maintainer listed in the README. Include:

- Affected version or commit.
- MCP client and operating system.
- Minimal reproduction steps.
- Expected and actual impact.

Please do not publish exploit details until there is a coordinated fix or a
reasonable disclosure window has passed.
