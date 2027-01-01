# Installation and Configuration

This guide covers Resolve requirements, the universal installer, supported MCP clients, server modes, and manual configuration.

## Requirements

- **DaVinci Resolve** 18.5+ (macOS, Windows, or Linux). **Studio** supports
  external scripting directly. The **free edition** does not — Blackmagic gates
  external scripting to Studio — but it is still reachable through the
  [free-edition in-app bridge](../README.md#free-edition-in-app-bridge), which
  runs inside Resolve from the **Workspace ▸ Scripts** menu (through 21.0.x; free
  21.1 no longer lists Python scripts there, and has only an opt-in, unsupported
  [Lua mailbox](reference/free-211-lua-bridge.md) for a few read-only calls).
  Everything below assumes Studio unless the bridge is in use
- **Python 3.10+** (the MCP SDK requires 3.10). **3.10–3.12 is the lowest-risk
  choice**; 3.13/3.14 also work on recent Resolve builds — see below
- DaVinci Resolve running with **Preferences > General > "External scripting using"**
  set to **Local**, or **Network** with `RESOLVE_SCRIPT_HOST` set to the Resolve
  host IP (`127.0.0.1` when Resolve and the MCP run on the same machine)

### Optional extras

The core install needs only Python, ffmpeg and the Resolve scripting API.
Several features need an additional package and **refuse with the install line
rather than guessing** if it is absent:

| Extra | Unlocks | Licence |
|---|---|---|
| **ffmpeg** on PATH | silence detection, dead-space markers, level measurement | LGPL/GPL, subprocess only |
| `numpy` | `plan_prebalance`, `plan_reference_match`, `sound_density_audit` | BSD |
| `librosa` | `plan_beat_cuts` (beat / bar / phrase detection) | ISC |
| `openai-whisper` | transcription and the word-level tools built on it | MIT |
| `open_clip_torch` | visual similarity, `find_similar` | MIT |
| `transformers` | CLAP audio embeddings | Apache-2.0 |
| `opencv-python` | additional frame analysis | Apache-2.0 |

`python scripts/doctor.py` reports which are present. `media_analysis`
`capabilities` covers the analysis stack in more detail.

**Install them into the environment the server runs from.** A managed install
uses its own virtualenv, and `pip install` from an unrelated shell puts the
package somewhere that interpreter never looks. Use the venv's own pip —
`<install>/venv/bin/pip` (`venv\Scripts\pip.exe` on Windows) — or activate it
first. Command-line tools that come with a package (`openai-whisper` installs a
`whisper` executable) are found in that venv's script directory automatically
since v2.98.2; before that they had to be on PATH by hand.

Model weights carry their own licences, separate from the code that loads them.

> **Python 3.13 / 3.14:** these are **allowed** — setup will use them and warn.
> Python 3.14 is verified working against DaVinci Resolve Studio 20.3.2. On
> *older* Resolve builds the scripting bridge may fail to load on 3.13+
> (`scriptapp("Resolve")` returns `None`); setup's connection check will tell you
> if that happens. If it does, install a 3.10–3.12 interpreter
> (`brew install python@3.12`, `pyenv install 3.12`, or python.org on Windows) and
> point the launcher at it with `DAVINCI_RESOLVE_MCP_PYTHON=/path/to/python3.12`.

### Checking the Python environment

Most connection failures that are not Resolve's preferences are Python. Run the
read-only doctor from the checkout, with any Python:

```bash
python3 scripts/doctor.py          # add --json for machine-readable output
```

It also lists every MCP server and control panel running on this machine with its
version, and warns when one is from an older version: restart the program that
started it, so that two servers never drive Resolve at the same time.

Besides paths and client configs, it checks the interpreter the server runs on.
Each problem is reported as `WARN` or `FAIL` with a `Fix:` line giving the exact
command:

| Check | Fails or warns when |
|---|---|
| **Python bitness** | The server's Python is 32-bit (Resolve's scripting library is 64-bit only), or its architecture is not one the `fusionscript` library is built for. The common case is an Intel Python running under Rosetta on an Apple silicon Mac. The library header is read directly, so a universal build counts as both. |
| **Python version for Resolve** | Below 3.10 (`FAIL`, the SDK floor). On 3.13+ it warns unless Resolve answered on this interpreter or the Resolve build is 20.3.2 or later. It fails if the scripting module is present but will not import. |
| **Client interpreter** | An MCP client config starts the server as a bare `python3` (resolved through the PATH the GUI app sees, not your shell's), or runs a different interpreter from the one doctor checked. |
| **Pythons on PATH** | Several are installed and the first is not the server's. This is `INFO` unless a bare client command or a 32-bit or too-old Python first on PATH makes it matter. |
| **Where fusionscript loads** | Never; this is `INFO`. External scripting loads `fusionscript` into the *server's* interpreter. Resolve's own Scripts menu, which the free-edition bridge runs from, uses a Python it finds itself. On macOS that is `PYTHON3HOME`, then `/usr/local/bin/python3`. The two need not match. |

`install.py` reuses an existing venv, so the fix for a wrong interpreter moves
the venv aside before re-running the installer with a 64-bit Python 3.12.
`npx davinci-resolve-mcp doctor` is the installer's dry run. It does not run
these checks.

Validated live coverage is based on **DaVinci Resolve 19.1.3 Studio** for the original API surface, plus **DaVinci Resolve 20.3.2 Studio** for the Resolve 20.0-20.2.2 scripting additions. Resolve 21 beta APIs are intentionally deferred until a stable release.

## Quick Start

```bash
# Make sure DaVinci Resolve Studio is running, then:
npx davinci-resolve-mcp setup
```

The npm launcher installs a managed copy in your user application-data directory
and then runs the universal Python installer from there. MCP client configs point
directly at the managed Python virtual environment and `src/server.py`, so Node
is not required after setup.

For source installs:

```bash
git clone https://github.com/samuelgursky/davinci-resolve-mcp.git
cd davinci-resolve-mcp

python install.py
```

The universal installer auto-detects your platform, finds your DaVinci Resolve installation, creates a virtual environment, and configures your MCP client — all in one step.

The installer and MCP server perform a best-effort update check against the latest GitHub release. The server check runs in the background, is throttled to once every 24 hours, and never installs code automatically. Set `DAVINCI_RESOLVE_MCP_UPDATE_CHECK=0` to disable it, or `DAVINCI_RESOLVE_MCP_UPDATE_INTERVAL_HOURS` to adjust the interval.

### Supported MCP Clients

The installer can automatically configure any of these clients:

| Client | Config Written To |
|--------|-------------------|
| Antigravity (Google) | `~/.gemini/config/mcp_config.json`, or `~/.gemini/antigravity/mcp_config.json` if that file already exists (all platforms) |
| Claude Desktop | `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS); `%APPDATA%\Claude\claude_desktop_config.json` (Windows, see MSIX note below) |
| Claude Code | `.mcp.json` (project root) |
| Cursor | `~/.cursor/mcp.json` |
| VS Code (Copilot) | `.vscode/mcp.json` (workspace) |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |
| Cline | VS Code global storage |
| Roo Code | VS Code global storage |
| Zed | `~/.config/zed/settings.json` |
| Continue | `~/.continue/config.json` |
| OpenCode | `~/.config/opencode/opencode.json` (or project-root `opencode.json`) |
| Codex CLI | `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`) — TOML `[mcp_servers.davinci-resolve]` |
| JetBrains IDEs | Manual (Settings > Tools > AI Assistant > MCP) |

You can configure multiple clients at once, or use `--clients manual` to get copy-paste config snippets.

`.mcp.json` and `.vscode/mcp.json` are written in the folder you run setup from,
with `npx` as well as with `python install.py`.

Running setup again is safe over a config you have edited. It updates what starts
the server (the command, its arguments and the variables the installer sets) and
keeps everything else: other servers, variables you added, tool approvals,
timeouts, a disabled entry. The previous file is saved beside it as a backup
first. Comments in a JSON config are lost from the new file and remain in the
backup. A config the installer cannot read or write is left as it is, and setup
ends with "Setup incomplete" and a non-zero exit status.

> **Windows MSIX note (Claude Desktop):** Claude Desktop for Windows is
> distributed as an MSIX package — even when downloaded from the official
> website. MSIX filesystem virtualization redirects the app's config to
> `%LOCALAPPDATA%\Packages\Claude_<publisherhash>\LocalCache\Roaming\Claude\claude_desktop_config.json`,
> and the app never reads the documented `%APPDATA%\Claude\` path (which may
> still exist on disk). The installer detects the virtualized location and
> writes there automatically. If the server does not appear in Claude Desktop
> after a manual setup, check both locations.

For [Autohand Code](https://github.com/autohandai/code-cli/), register the managed launcher after setup:

```bash
autohand mcp add davinci-resolve npx davinci-resolve-mcp server
```

Autohand adds npx's `-y` flag automatically. Add `--scope project` after `mcp add` to keep the registration in the current workspace.

### Installer Options

```bash
npx davinci-resolve-mcp setup                 # Interactive npm setup
npx davinci-resolve-mcp setup --clients all   # Configure all clients
npx davinci-resolve-mcp doctor                # Dry-run environment/config check
npx davinci-resolve-mcp server                # Launch the managed MCP server
npx davinci-resolve-mcp control-panel         # Launch the local control panel
npx davinci-resolve-mcp sync                  # Re-copy the managed install (repair)
npx davinci-resolve-mcp sync --force          # Also replace a newer install with this version

python install.py                              # Interactive mode
python install.py --clients all                # Configure all clients
python install.py --clients cursor,claude-desktop  # Specific clients
python install.py --clients manual             # Just print the config
python install.py --dry-run --clients all      # Preview without writing
python install.py --no-venv --clients cursor   # Skip venv creation
```

The `npx` commands run from a managed copy of the package. A launcher copies
itself into that directory only when it has to: on first use, when it is newer
than what is installed, when the last update did not finish, or when something
that version ships is missing. Launching at the installed version copies
nothing, and two clients starting together take turns. A git checkout is the
exception and copies on every launch, since its files change without its
version changing.
A launcher **older** than the install (a plugin pins its version) leaves the
newer install in place and runs it, saying so on stderr; `sync --force` is the
way to put the older version back. `doctor` reports on the install as it is and
does not update it (from a git checkout it syncs first). `sync --if-needed`
applies the rule a server launch uses, and `DAVINCI_RESOLVE_MCP_SYNC_COPY_ONLY=1`
updates by copying in place on filesystems where directory renames misbehave.

The launcher replaces only a folder it can recognise as its own, by the
`.davinci-resolve-mcp-managed.json` file it writes there. Pointing
`DAVINCI_RESOLVE_MCP_INSTALL_ROOT` at a git clone or at any other folder with
files in it is refused and changes nothing. If something inside the install is a
link, the update replaces the link and leaves what it points to alone.

`--dry-run` writes nothing: no managed copy, no virtual environment, no
dependencies, no saved preferences. Paths given to `batch` and `cli` are relative
to the folder you run them from.

An existing virtual environment that no longer starts is renamed to
`venv.bak-<time>` and a new one is made.

### Updating and Rolling Back a Git Clone

The updater moves a clone forward to the newest release, not to unreleased
commits on `main`. With uncommitted changes it either stops or, where the update
is asked to stash them, puts them back afterwards; if they do not go back
cleanly, they stay in `git stash` and the result says so.
Rolling back returns to the build before the last update that changed something.
It is refused when the clone has commits of its own, since they would be lost.

### Server Modes

The MCP server comes in two modes:

| Mode | File | Tools | Best For |
|------|------|-------|----------|
| **Compound** (default) | `src/server.py` | 37 | Most users — fast, clean, low context usage |
| **Full** | `src/server.py --full` | 390 | Power users who want one tool per API method |

The compound server's `timeline_item` tool includes dedicated actions for common workflows:

| Category | Actions | Parameters |
|----------|---------|------------|
| **Retime** | `get_retime`, `set_retime` | process (nearest, frame_blend, optical_flow), motion_estimation (0-6) |
| **Transform** | `get_transform`, `set_transform` | Pan, Tilt, ZoomX/Y, RotationAngle, AnchorPointX/Y, Pitch, Yaw, FlipX/Y |
| **Crop** | `get_crop`, `set_crop` | CropLeft, CropRight, CropTop, CropBottom, CropSoftness, CropRetain |
| **Composite** | `get_composite`, `set_composite` | Opacity, CompositeMode |
| **Audio** | `get_audio`, `set_audio` | Volume, AudioSyncOffset (audio Pan is refused) |
| **Keyframes** | `get_keyframes`, `add_keyframe`, `modify_keyframe`, `delete_keyframe`, `set_keyframe_interpolation` | property, frame, value, interpolation (Linear, Bezier, EaseIn, EaseOut, EaseInOut) |

The installer uses the compound server by default. To use the full server:
```bash
python src/server.py --full    # Launch full 390-tool server
```

`src/resolve_mcp_server.py` no longer starts a server: it ran the granular tools
without safe mode, the audit log or timeline locks. It now exits with an error
naming `src/server.py --full`; point any MCP config still using it at that
command, or re-run `python install.py`.

### Local Control Panel

The repository includes a local, single-user control panel for server status,
Resolve clip visibility, source-safe media-analysis jobs, and the searchable
analysis index. Persisted analysis jobs refresh the index automatically after
successful slices; the manual Build Index action is for rebuilding from existing
reports.

From the repository root:

```bash
venv/bin/python -m src.control_panel
```

This opens the browser by default. Use `--no-open` to run only the localhost
server, or `--port` to choose a different port:

```bash
venv/bin/python -m src.control_panel --no-open --port 8766
```

You can also ask an AI coding agent: **"Open the Resolve MCP control panel for
this repo."** The agent should launch the command above and open the local URL.

### Manual Configuration

If you prefer to set things up yourself, add to your MCP client config:

```json
{
  "mcpServers": {
    "davinci-resolve": {
      "command": "/path/to/venv/bin/python",
      "args": ["/path/to/davinci-resolve-mcp/src/server.py"],
      "env": {
        "RESOLVE_SCRIPT_API": "/path/to/DaVinci Resolve/Developer/Scripting",
        "RESOLVE_SCRIPT_LIB": "/path/to/fusionscript.so-or-dll",
        "PYTHONPATH": "/path/to/DaVinci Resolve/Developer/Scripting/Modules"
      }
    }
  }
}
```

Codex CLI uses TOML instead. Add to `~/.codex/config.toml` (or
`$CODEX_HOME/config.toml`):

```toml
[mcp_servers.davinci-resolve]
command = "/path/to/venv/bin/python"
args = ["/path/to/davinci-resolve-mcp/src/server.py"]
env = { RESOLVE_SCRIPT_API = "/path/to/DaVinci Resolve/Developer/Scripting", RESOLVE_SCRIPT_LIB = "/path/to/fusionscript.so-or-dll", PYTHONPATH = "/path/to/DaVinci Resolve/Developer/Scripting/Modules" }
```

Paths must be absolute — Codex does not expand `~`. Run
`python install.py --clients codex` to have the installer write this block for
you (it merges into an existing config and leaves your other servers and
comments alone).

#### Installing the agent skills (Codex and Claude Code)

The workflow skills (editing, color, audio, conform, delivery, media analysis
and more) install as a plugin:

```bash
# Codex CLI
codex plugin marketplace add samuelgursky/davinci-resolve-mcp
codex plugin add davinci-resolve-mcp@davinci-resolve-mcp

# Claude Code
claude plugin marketplace add samuelgursky/davinci-resolve-mcp
claude plugin install davinci-resolve-mcp@davinci-resolve-mcp
```

**The plugin also installs both MCP servers** (`davinci-resolve` and
`davinci-resolve-advanced`), run through `npx`. If you already added them to
this client by hand or with `install.py`, remove those entries first, or keep
them and skip the plugin, so the servers are not set up twice.

Do not link `docs/` into a skills folder such as `~/.codex/skills/`.
`docs/SKILL.md` is a reference document without the YAML frontmatter a skill
needs, so skill loaders reject it. The skills themselves are in
`.agents/skills/*/SKILL.md`, and the plugin ships standalone copies from
`plugins/davinci-resolve-mcp/skills/`.

#### Which Resolve install the server will load

The server loads Resolve's scripting library and module into its own process.
When the config does not name them, it looks in the standard install folders
and at the Resolve **you** are running; another user's Resolve is ignored. On
macOS and Linux it then refuses a file that belongs to another ordinary user
(you, root and administrators are accepted) or that sits in a folder anyone can
write to. The server log names the file and the reason.

If your install is refused but you trust it, for example a shared external
drive whose top folder is open to everyone, name it in `RESOLVE_SCRIPT_LIB` and
`RESOLVE_SCRIPT_API`. Paths you set yourself are used without this check.

Not covered: on Windows file owners are not checked, and a server run as
administrator can see every user's Resolve. On macOS, Resolve's own installer
lets every local account edit its scripting folder; the server accepts that,
because refusing it would refuse every standard install.

On Windows, installer-generated configs also include `PYTHONHOME`. That scopes Resolve's Python binding to the selected interpreter and avoids the Resolve 20.3 multi-Python crash reported in [Issue #26](https://github.com/samuelgursky/davinci-resolve-mcp/issues/26).

For Resolve's **Network** scripting mode, add
`"RESOLVE_SCRIPT_HOST": "127.0.0.1"` to the `env` object above, replacing the
address when Resolve runs on another host. When this variable is present, the
server uses Resolve's explicit IP-targeted `scriptapp` call with a bounded
connection timeout. Set `RESOLVE_SCRIPT_TIMEOUT` to override the default
five-second timeout with a positive finite number of seconds. The installer
includes both values in generated client configs when they are present in its
environment.

Network scripting permits remote control of Resolve. Prefer Local mode when
remote access is unnecessary; otherwise restrict access with host firewall and
network controls.

The MCP server's own networked transport (`--transport streamable-http` or
`sse`) binds `127.0.0.1:8000` by default and requires `Authorization: Bearer
<token>` on every request (`DAVINCI_MCP_TOKEN`, or a generated one). To serve a
client on another machine, set `DAVINCI_MCP_HOST` to the address to bind and,
if clients reach the box by a DNS name rather than that address, list the names
in `DAVINCI_MCP_ALLOWED_HOSTS` (comma-separated). The transport keeps
DNS-rebinding protection on, pinned to the bind host, loopback, and those
names; a request whose `Host` header is none of them gets 421. A wildcard bind
(`0.0.0.0` / `::`) with no names listed turns the Host check off, since a
client never sends the wildcard as its Host, and the bearer token is then the
only gate. Restrict a non-loopback bind with a host firewall.

`--host` and `--port` set the address on the command line and win over
`DAVINCI_MCP_HOST` / `DAVINCI_MCP_PORT`. `--full` combines with `--transport`
to serve the granular server over the network:

```bash
python3 src/server.py --transport streamable-http --host 192.168.1.50 --port 8000
python3 src/server.py --full --transport streamable-http --port 8001
```

One networked server can serve several clients. Each client's confirm tokens
are its own, records name the client that acted, and
`resolve_control(action="connected_clients")` lists who is connected. Every
client still drives the same Resolve, open project and current timeline. Give
concurrent agents their own timelines, pin them on each call, and have each
agent lock its timeline (`timeline(action="lock")`). Another client's writes
to a locked timeline are then refused until the holder unlocks, disconnects or
goes idle for `RESOLVE_MCP_TIMELINE_LOCK_IDLE` seconds (default 1800). Two
networked servers can run side by side on different ports; the control panel
shows the one that started last.

Calls take turns, because Resolve runs one scripting call at a time. A call that
waits longer than `RESOLVE_MCP_GATE_TIMEOUT` seconds (default 30) for the calls
in front of it returns `RESOLVE_BUSY` instead of running. Set it higher in the
server's environment if you prefer long queues. The running call is never cut off.

A Resolve call that never returns cannot be interrupted from inside the server.
Set `RESOLVE_MCP_ISOLATED_CONNECTION` to `1` in the server's environment to make the
connection from a child process instead, which the server ends and replaces when a
call passes its limit: 30 seconds for a read, 5 minutes for a change, an hour for
speech and image analysis, project archives and blocking renders. A change that was
cut off reports `OUTCOME_UNKNOWN` and is never sent again by itself. It is off by
default. Each call then takes a fraction of a millisecond longer, a call cannot send
more than 1 MB, and a change that takes longer than its limit is reported as unknown
although Resolve may finish it. It applies to Local and Network scripting, in the
server, the control panel and the command line; the in-app bridge is a process of its
own already.

Run the read-only doctor against Network mode explicitly:

```bash
python3 scripts/doctor.py --resolve-host 127.0.0.1
python3 scripts/doctor.py --resolve-host resolve.example.test --resolve-timeout 12.5
```

When the compound server is running, `resolve_control(action="get_version")`
includes the local MCP version, the last update-check status, and the current
update decision under the `mcp` key. `resolve_control(action="mcp_update_status",
params={"force_check": true})` performs an explicit foreground check.

### Keep pictures out of results

A tool result goes to whichever model provider your MCP client uses, and so do the
frames, thumbnails and exported stills in it. To keep pictures out of results, set this
in the server's environment:

```bash
RESOLVE_MCP_FRAMES=off
```

To allow pictures only for certain providers, name the one your client uses. Pictures are
sent for `anthropic`, `openai`, `google-vertex` and `google`, and held back for any other
name:

```bash
RESOLVE_MCP_MODEL_PROVIDER=anthropic
```

The rest of the result is still sent, with a note that says why the picture is missing.
The server cannot check which provider your client really uses, and a consumer plan can
have different training terms from the same company's API, so check your own. With neither
set, pictures are sent. This covers pictures inside results only: an agent that can read
files on the same machine can still open a frame from its path.

If your client reaches its models through a relay, gateway or reseller, that service
receives every prompt, transcript and picture too. Before you send client footage through
one, read who operates it, how long it keeps request content, and whether its terms allow
confidential material at all. The project's own position is in the
[Sponsorship and Provider Policy](sponsorship.md).

### MCP Update Policy

The server keeps update checks non-interactive so MCP stdio startup remains safe
for every client. The installer is the human-facing prompt surface: when a newer
GitHub release is available, interactive installs can update now, continue,
snooze for 24 hours, ignore that release, enable safe auto-update, or disable
checks for the checkout.

Safe auto-update only runs for clean git checkouts with a configured upstream,
and applies `git fetch --tags --prune` followed by `git pull --ff-only`. If the
checkout has local changes, no upstream, or a non-fast-forward update, the
installer continues with the current build.

Installer flags:

```bash
python install.py --update-now
python install.py --update-policy prompt
python install.py --update-policy auto
python install.py --update-policy notify
python install.py --update-policy never
python install.py --clear-update-preferences
```

The same local defaults are available from chat through
`setup(action="get_defaults")` and `setup(action="set_defaults")`. For example,
`{"defaults":{"updates":{"mode":"notify"}}}` changes the MCP update policy
without rerunning the installer. `updates.check_interval_hours` and
`updates.snooze_hours` can also be set from the same setup tool; environment
variables still take precedence when present.

Environment controls:

```bash
DAVINCI_RESOLVE_MCP_UPDATE_CHECK=0
DAVINCI_RESOLVE_MCP_UPDATE_MODE=prompt|auto|notify|never
DAVINCI_RESOLVE_MCP_UPDATE_INTERVAL_HOURS=24
DAVINCI_RESOLVE_MCP_UPDATE_SNOOZE_HOURS=24
DAVINCI_RESOLVE_MCP_UPDATE_STATE=/path/to/update-check.json
```

Platform-specific paths:

| Platform | API Path | Library Path |
|----------|----------|-------------|
| macOS | `/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting` | `fusionscript.so` in DaVinci Resolve.app |
| Windows | `C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting` | `fusionscript.dll` in Resolve install dir |
| Linux | `/opt/resolve/Developer/Scripting` | `/opt/resolve/libs/Fusion/fusionscript.so` |
