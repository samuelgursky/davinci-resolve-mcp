# Free Resolve 21.1: the opt-in Lua mailbox bridge

Status: **unsupported tier, off by default.** Answers issue #203.

Resolve 21.1 moved Python scripting to Studio. On the free edition the
**Workspace ▸ Scripts** menu no longer lists `.py` files, so the in-app Python
bridge cannot start there. The **Workspace ▸ Console** still runs Lua 5.1
(LuaJIT) with `resolve` in scope, but without `io`, `require` or
`os.execute`, so a Lua script has no ordinary way to answer a process outside
Resolve.

This bridge works around that with two things the Console does still have:

- `loadfile`, to read a request the client wrote into a private folder, and
- Fusion's `fu:SetPrefs` / `fu:SavePrefs(path)`, which writes the Fusion
  preferences, including one value we set, to a file path we pick. That is the
  reply.

`SavePrefs` writing to a path of our choosing is **undocumented**. Blackmagic
made the scripting split on purpose, and a point release can take any of this
away: free 21.1.2 on macOS is reported (not measured here) to have no `dofile`
in its Console. So the bridge is opt-in, reports `tier: "unsupported"` with a
warning everywhere it shows up, and nothing uses it unless you install it.

## Set up

```bash
python scripts/install_resolve_bridge.py --lua-bridge
```

That creates a private mailbox at `~/.davinci-resolve-mcp/lua-bridge/` (only
your account can read it: an explicit Windows ACL with inheritance removed, and
any file already inside reset to it; or mode 0700 on macOS/Linux), writes a
fresh signing key, and prints one line.
Open Resolve, then **Workspace ▸ Console**, and paste that line:

```lua
dofile([[C:\Users\you\.davinci-resolve-mcp\lua-bridge\resolve_lua_bridge.lua]])
```

The Console stays busy while the loop runs. That is the price of a UI-thread
loop: it is also what keeps every Resolve call on the thread Resolve expects.
Only one Console loop can run at a time.

Check it from a terminal:

```bash
python scripts/resolve_lua_bridge.py status     # never touches Resolve
python scripts/resolve_lua_bridge.py health
python scripts/resolve_lua_bridge.py project
python scripts/resolve_lua_bridge.py timelines
python scripts/resolve_lua_bridge.py bench -n 50
python scripts/resolve_lua_bridge.py stop       # signed shutdown; the Console returns
```

`python scripts/install_resolve_bridge.py --disable-lua-bridge` turns it off:
it deletes the `enabled` marker, which also stops a running loop within a
second, and keeps the files. `--remove-lua-bridge` also deletes the folder:
key, runtime, and the heartbeat, which holds a copy of your Fusion prefs.
`--lua-bridge --rotate-token` issues a new key. A loop serves only while a
file named after its own key (`key-<id>`, a hash that does not reveal the key)
exists, so rotating deletes the old key's file and the old loop stops the next
time it looks, however long a busy Resolve or a dialog kept it from looking;
it cannot carry on under the new `enabled` marker. The installer waits up to
5 s for the old loop's signed heartbeat to say "stopped" and tells you whether
it did. Then start the loop again. A loop keeps the code it started with, so
after updating, stop it and paste the start line again.

Once it is installed, `resolve_control action=observe` and
`python scripts/resolve_lua_bridge.py status` show the full report: alive or
not, heartbeat age, mailbox privacy, the Console primitives found, notes on
them, and what to do next. `python scripts/doctor.py` prints whether the loop
runs (with heartbeat age and the notes when it does), the tier and warning,
and a FAIL if the mailbox is not private. Both doctor and observe only read:
they read the heartbeat once and remove nothing.

## What it can do

Three read-only operations plus a stop:

| op | returns |
|---|---|
| `health` | product, version, edition, current page, current project, and the surface: operations, tier, transport, primitives found, limits |
| `get_project` | the current project's name, timeline count and current timeline |
| `list_timelines` | name, index, start and end frame of each timeline (capped at 8192) |
| `shutdown` | ends the loop (signed like everything else) |

`get_project` and `list_timelines` return the same shapes as the Python
bridge's operations of the same name, and a test runs both against the same
fake Resolve to keep it that way. `health` differs on purpose: it reports the
tier, transport, Console primitives and limits, and has no `policy` (no
operation here takes a path).

The MCP tools do not run over this transport yet: they go through the generic
`call` operation, which this first cut deliberately leaves out. Use it from
Python with `src.utils.resolve_lua_mailbox.connect()`, or through the CLI.

## Security model

The guarantees, and where each one is enforced and tested:

1. **Data, not code.** The Lua side has a fixed table of named operations and
   dispatches by name (`rawget(OPS, name)`). A request file is Lua only because
   `loadfile` is the one way left to read a file, and nothing in it runs until
   it is proven to be data:
   - `loadfile(path, "t")` compiles source text only. Precompiled bytecode is
     refused, since LuaJIT does not verify bytecode.
   - The compiled chunk's bytecode (`string.dump`) must match, instruction for
     instruction, a reference compiled at start-up from
     `function() return { v = 1, canonical = "", signature = "" } end`: one
     function, no upvalues, one constant table, "copy it and return it". A
     chunk that calls anything, reaches a string method, reads a global, loops,
     concatenates or defines a function compiles to something else and is
     refused unrun. A table constructor of literals is the only source that
     passes.
   - Only then does it run, with an empty environment (`setfenv(chunk, {})`),
     and the result must be a plain table of exactly
     `{ v = number, canonical = string, signature = string }`. An oversized
     request is refused before the signature is computed.

   The loop refuses to start in a Console that cannot do this check (no
   `string.dump`, or not LuaJIT 2.1). Request parameters live inside
   `canonical`, a JSON string, parsed by a strict decoder that accepts only the
   bytes Python's `canonical_request` would write for the value: key order,
   spacing, escapes and number spellings Python does not produce are refused
   (tests compare against `json.dumps` on random values). Tests feed it hostile
   files (pattern backtracking, string doubling, loops, string methods, nested
   functions, bytecode) and check each is refused unrun and fast, and a source
   scan (comments and strings stripped) fails on any `load`, `loadstring`,
   `dofile`, `require`, `io.*`, `ffi.*`, `os.execute`, `debug.sethook`,
   `coroutine.*`, `Execute`, `RunScript` or `DoAction` call, and on
   `string.dump` anywhere but the bytecode check.

   What a hostile file can still do is be big: it is compiled before its size
   can be known (there is no `io` to ask), so a huge one would stall Resolve
   while it compiles. Writing one takes write access to the private mailbox,
   which also holds the runtime you `dofile`.
2. **Signed.** HMAC-SHA256 over `canonical_request` (sorted keys, compact
   separators, ASCII-only, no `signature` field), the same bytes and the same
   checks as `src/utils/resolve_bridge.py`: protocol version, integer
   timestamp within the skew window (60 s), one-use nonce (cache kept for
   twice the skew, bounded). The signature is checked over the raw bytes
   **before** the JSON is parsed. Replies are signed too, and bound to the
   request's session, sequence number and nonce. SHA-256 and HMAC are pure
   Lua on LuaJIT's `bit` library; tests check them against the NIST vectors
   (including one million `a`), RFC 4231 cases 1–4, 6 and 7, and `hashlib` on
   random input, and check Python-signed requests verify in Lua and the
   reverse.
3. **Private mailbox.** Created by the installer, readable by your account
   only (on Windows: you, plus SYSTEM and Administrators, who can read every
   file anyway, the same set Python's own private `mkdir` writes; checked by
   SID, owner checked, protected from inheritance; on Windows every file inside
   is checked too, since a file with an ACL of its own can be opened by full
   path without listing the folder, including in subfolders), and checked
   again before every connect: a
   widened ACL or mode refuses to connect. The client deletes its request and
   reply files when the call ends, whether it succeeded, failed or timed out.
   A reply written after its caller gave up is removed by the next call or
   `status`. Files a killed client left go on a later call: at once if they
   belong to an earlier loop session, otherwise once the loop is eight numbers
   past them or they are two minutes old. That matters:
   `SavePrefs` writes *all* your Fusion preferences into each reply file,
   paths included. The heartbeat (`status.prefs`) is one such file; it stays
   until `--remove-lua-bridge` deletes the folder.
4. **Opt-in and honest.** Off unless installed; `enabled` marker required at
   every poll. `health` replies carry `tier: "unsupported"`; `status`,
   `observe` and `doctor` show the tier and the warning; the client logs the
   warning when it connects.
5. **Tested offline.** `tests/test_resolve_lua_bridge.py` runs the real Lua
   loop in LuaJIT (via `lupa`) against a fake Resolve, end to end through the
   Python client, plus hostile request files, replay, skew, tampering,
   wrong-key replies, stale sessions, and Lua/Python operation-name parity.
   CI installs `lupa==2.9` on Linux and Windows. Its macOS wheels have no
   LuaJIT, so there (and anywhere without `lupa`) those tests skip with that
   reason and the rest run.

What it does not protect against: anything already running as your user can
read the key, as with every bridge in this project.

## Robustness

- Requests are written atomically (temp file, then rename); the loop retries a
  file it caught mid-rename. Replies are signed, so a half-written one fails
  verification and is re-read rather than trusted.
- One client at a time: an OS file lock on `client.lock` (flock, or a Windows
  byte-range lock), held for milliseconds and released by the OS if a client
  dies, so there is no stale lock to take over. A call that cannot get it
  fails as `mailbox_busy`: nothing was sent, so it is not reported as a
  timeout.
  Request numbers continue across clients; the loop looks a few numbers ahead,
  and the client never picks one beyond that or one the loop may still be
  working on, so calls abandoned on timeout do not wedge it.
- Every call has a deadline. A loop that is not running fails fast with a
  clear message and the line to paste, read from a signed heartbeat
  (`status.prefs`, every 2 s), not by waiting out a timeout.
- `SavePrefs` deletes and rewrites its file. Live, `status.prefs` was absent
  for about 0.4 ms of each rewrite and now and then briefly locked, so the
  client re-reads it for up to 0.2 s before calling the loop stopped. Doctor
  and observe read once: a half-written or locked heartbeat is reported as
  "unknown"; one caught in the brief absent gap reads as not running, which
  `resolve_lua_bridge.py status` settles.
- The reply preference is blanked (set to `""`) after each `SavePrefs`, also
  when `SavePrefs` raised, and once more when the loop starts in case Resolve
  ever died between the two. `SavePrefs(path)` writes only the file named;
  your real `Fusion.prefs` was not modified during the measured session.
  Resolve may save its in-memory prefs on exit, which would leave an empty
  `Reply = ""` there, never a reply.

## Measured

Contributor-validated on free 21.1.1.10, Windows 11 Pro (build 26300).
Not measured on macOS or Linux. Free 21.1.2 on macOS is reported (not measured
here) to lack `dofile`; if so, the start line will not work there as written.

What the Console had (`python scripts/resolve_lua_bridge.py status`):

| primitive | free 21.1.1.10, Windows 11 |
|---|---|
| `loadfile`, `setfenv`, `dofile`, `loadstring` | present |
| `bit` | present |
| `bmd.fileexists`, `bmd.wait` | present |
| `ffi` | present |
| `string.dump` | present (the literal-table check) |
| `debug.sethook` | absent (not needed: nothing in a request runs until proven data) |
| `io`, `require`, `os.execute` | absent |
| LuaJIT | 2.1.1785558812, x64, JIT on |

Round trips (`python scripts/resolve_lua_bridge.py bench -n 50`, project open
on the Edit page, one timeline):

| op | median | p95 | max |
|---|---|---|---|
| `health` | 26.4 ms | 43.9 ms | 55.2 ms |
| `get_project` | 26.3 ms | 35.9 ms | 44.0 ms |
| `list_timelines` | 26.8 ms | 38.4 ms | 39.3 ms |

Python side: `sign_request` 9.5 µs; HMAC over 1 MiB 0.5 ms. Offline under
LuaJIT (lupa), the pure-Lua SHA-256 hashes 1 MiB in about 16 ms.
All 150 calls succeeded; the mailbox held only its fixed files afterwards.

Also live: a request file calling a string method was answered
`refused: not a table of literals`, and a precompiled-bytecode file
`attempt to load chunk with wrong mode`, each in about 60 ms with the loop
serving on afterwards. A signed `stop` ended the loop and returned the Console.

## Follow-ups (ready, not in this change)

- More named read operations through the same dispatch (bins, clips, timeline
  items, markers, render jobs), each with a Python twin and parity test.
- The generic `call` / `list_methods` / `get_attribute` / `release_handles`
  surface, so the MCP server itself can use this transport.
- If a build's Console exposes `ffi`, a loopback socket would cut latency to
  milliseconds. It is a bigger trust change (a listener inside Resolve), so it
  should be its own discussion.
