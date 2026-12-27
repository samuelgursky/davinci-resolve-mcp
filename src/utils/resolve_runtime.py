"""Which Resolve is running, and how — GUI, headless, or nothing at all.

The scripting API cannot answer this. Measured on Studio 19.1.3.7: a `-nogui`
instance returns a real page from `GetCurrentPage()`, the same product and
version strings, and identical results for every UI-shaped call tried —
`OpenPage` for all seven pages, layout preset save/export/load/delete, Gallery
handles, Fusion comps. There is no handle to interrogate and no capability to
sniff. See `docs/reference/headless-cli.md`.

So the mode is read from the operating system: the argument vector of the
running Resolve process. That is the only place `-nogui` is visible.

Why an agent needs to know, given that headless turned out to be capability-
identical:

  - **Modals.** A GUI Resolve can raise a dialog no script can dismiss, and
    project switching does exactly that when the outgoing project has unsaved
    changes. Headless cannot. An agent that knows it is headless can take the
    fast path; one that knows it is not can take the careful one.
  - **Honest errors.** "Resolve is running but not answering" reads very
    differently when the instance is a headless render worker than when it is
    the editor the user is looking at.
  - **Launching.** Starting a GUI Resolve on a machine whose user is mid-session
    is rude; starting a second instance of any kind is worse. Both need the
    current mode, not just a yes/no on "is it running".
"""

from __future__ import annotations

import html
import os
import platform
import re
import subprocess
from typing import Any, Dict, List, Optional

from .install_trust import distrust_reason, may_load

#: Process paths that mean a DaVinci Resolve application is running. Not the
#: full path: the free App Store build lives at `/Applications/DaVinci
#: Resolve.app`, App Store Studio at `/Applications/DaVinci Resolve Studio.app`,
#: and the installer build inside `/Applications/DaVinci Resolve/`. The Studio
#: name is its own pattern — `DaVinci Resolve Studio.app` does not end with
#: `DaVinci Resolve.app`.
RESOLVE_PROCESS_PATTERNS = (
    "DaVinci Resolve Studio.app/Contents/MacOS/Resolve",  # macOS, App Store Studio
    "DaVinci Resolve.app/Contents/MacOS/Resolve",         # macOS, installer and free App Store
    "Resolve.exe",                                        # Windows
    "/opt/resolve/bin/resolve",                           # Linux
    "/resolve/bin/resolve",                               # Linux, in a folder of the user's choice
)

#: NixOS keeps each version in a store folder of its own, `/nix/store/<hash>-davinci-
#: resolve-studio-21.2.1/bin/resolve` (#484). The folder name has to say Resolve: every
#: package in the store has a `bin`.
_NIX_EXECUTABLE = re.compile(r"/nix/store/[^/\s]*davinci-resolve[^/\s]*/bin/resolve(?=\s|$)")

#: Resolve on Linux runs a second process with the same path and arguments as the
#: application. Only the short process name tells them apart (#484).
_LINUX_MONITOR = "resolve monitor"

#: The documented headless switch. Blackmagic spells it exactly this way on all
#: three platforms.
HEADLESS_FLAG = "-nogui"

#: Set to 1 to make this server's auto-launch start Resolve without a UI.
ENV_PREFER_HEADLESS = "DAVINCI_RESOLVE_HEADLESS"

#: macOS puts the editions in different places. Installer first, then App Store
#: Studio, then the free App Store app: a machine with the installer still
#: starts that one, and a machine with both App Store editions starts Studio.
MACOS_RESOLVE_APPS = (
    "/Applications/DaVinci Resolve/DaVinci Resolve.app",
    "/Applications/DaVinci Resolve Studio.app",
    "/Applications/DaVinci Resolve.app",
)


_PID_PREFIX = re.compile(r"^\s*(\d+)\s+(.*)$")


def _run_ps(columns: str) -> Optional[List[str]]:
    """`ps -Awwo <columns>` as lines, or None when it cannot be run.

    `-ww` on purpose: without it BSD ps may cut long command lines to the
    terminal width, and a cut line no longer ends in the executable. Not
    reproduced here (the Resolve path is 70 characters), but the second-
    instance guard should not depend on where a launch argument happens to
    fall relative to a column limit.
    """
    try:
        out = subprocess.run(
            ["ps", "-Awwo", columns], stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except Exception:  # pragma: no cover - defensive; an unknown answer is None
        return None
    if out.returncode != 0 and not out.stdout:
        return None
    return (out.stdout or "").splitlines()


def _split_pid(line: str, index: int):
    """(pid, field) for a `pid=,<col>=` row; a row with no pid gets a synthetic one.

    The synthetic pid is the row index, so two column listings of the same
    length join row-by-row. That is what keeps a fake process table written as
    bare command lines (the shape every existing test uses) meaningful: it is
    read as both the executable column and the argv column of one process.
    """
    match = _PID_PREFIX.match(line)
    if match:
        return int(match.group(1)), match.group(2)
    return -(index + 1), line


def _windows_wmic_rows(stdout: str) -> List[Dict[str, Optional[str]]]:
    """`key=value` lines, one blank-separated block per process.

    The name and path are read as well as the command line, for the reason given
    in `_windows_cim_rows`: an elevated Resolve withholds its command line, and a
    reader that asked for nothing else saw no Resolve at all. ProcessId is the last
    key WMIC prints, so it ends a block. A line that is not `key=value` is taken as
    a bare command line with a synthetic negative pid: the executable match drops it
    unless it names Resolve.
    """
    rows: List[Dict[str, Optional[str]]] = []
    block: Dict[str, str] = {}
    for index, line in enumerate(stdout.splitlines()):
        key, separator, value = line.strip().partition("=")
        if not separator or key not in ("CommandLine", "ExecutablePath", "Name", "ProcessId"):
            if line.strip():
                rows.append({"pid": -(index + 1), "comm": None, "args": line})
            continue
        block[key] = html.unescape(value.strip())  # the /value format escapes & as &amp;
        if key == "ProcessId":
            rows.append({"pid": int(value) if value.strip().isdigit() else -(index + 1),
                         "comm": block.get("ExecutablePath") or block.get("Name") or None,
                         "args": block.get("CommandLine") or None})
            block = {}
    return rows


def _windows_cim_rows(stdout: str) -> List[Dict[str, Optional[str]]]:
    """`ProcessId`, `ExecutablePath` and `CommandLine`, tab-separated per row.

    Four columns rather than the command line alone, because they fail
    independently exactly as they do on POSIX. Measured on build 26200 by the
    reporter of #210, querying as an unelevated user: for a process the caller
    cannot fully read, CIM still returns the row with `ProcessId` and `Name`
    populated and `CommandLine` NULL — the *column* is access-restricted, not
    the row. Reading only the command line would turn such an instance into no
    row at all: an empty list, which does not mean "undeterminable", it means
    "nothing is running", and that is the answer that launches a second
    Resolve on top of a live one.

    `Name` rather than `ExecutablePath` alone is the reason this holds. That
    measurement showed `Name` surviving the access restriction; it did not
    show `ExecutablePath` surviving it, and for a protected process that field
    is commonly empty too. So the executable column falls back to the bare
    process name, which `RESOLVE_PROCESS_PATTERNS` already matches — enough to
    prove an instance is up, while the mode stays honestly unknown, since
    `-nogui` is only ever visible in the command line.

    Split at most three times: a command line may itself contain tabs, and it
    is the last field, so everything after the third separator belongs to it.
    """
    rows: List[Dict[str, Optional[str]]] = []
    for index, line in enumerate(stdout.splitlines()):
        if not line.strip():
            continue
        fields = line.split("\t", 3)
        fields += [""] * (4 - len(fields))
        try:
            pid = int(fields[0].strip())
        except ValueError:
            pid = -(index + 1)
        rows.append({"pid": pid,
                     "comm": fields[2].strip() or fields[1].strip() or None,
                     "args": fields[3].strip() or None})
    return rows


#: PowerShell equivalent of the WMIC query, emitting the four columns above.
#: The output encoding is forced because the default console codepage mangles
#: a non-ASCII install path before Python ever sees it.
_CIM_COMMAND = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "Get-CimInstance Win32_Process -Filter \"name='Resolve.exe'\" | "
    "ForEach-Object { \"$($_.ProcessId)`t$($_.Name)`t$($_.ExecutablePath)`t$($_.CommandLine)\" }"
)

#: Readers for the Windows process table, tried in order until one answers.
#:
#: WMIC first, so a machine that still has it behaves exactly as it did before
#: — but **WMIC was removed in Windows 11 build 26200** and is neither on PATH
#: nor at its old System32\wbem location, so on current Windows it raises
#: FileNotFoundError and every tool refused with "Resolve is not running"
#: while Resolve sat in front of the user (#210). Keeping the old reader first
#: costs nothing precisely because absence fails instantly rather than burning
#: the timeout. Windows PowerShell 5.1 ships with Windows; `pwsh` is the
#: cross-platform 7.x binary, tried last for a machine that has only that one.
#:
#: `None` is returned only when NO reader ran. A reader that ran and found
#: nothing returns an empty list, which is a different answer.
WINDOWS_PROCESS_READERS = (
    (["wmic", "process", "where", "name='Resolve.exe'", "get",
      "CommandLine,ExecutablePath,Name,ProcessId", "/value"],
     _windows_wmic_rows),
    (["powershell", "-NoProfile", "-NonInteractive", "-Command", _CIM_COMMAND],
     _windows_cim_rows),
    (["pwsh", "-NoProfile", "-NonInteractive", "-Command", _CIM_COMMAND],
     _windows_cim_rows),
)


def _process_table() -> Optional[List[Dict[str, Optional[str]]]]:
    """One row per process: `{pid, comm, args}`, or None when undeterminable.

    Two columns because they fail independently. `args` is the argument
    vector, the only place `-nogui` is visible — but the kernel refuses to
    expose it for some processes (ps prints `(Resolve)` in parentheses) and a
    launch argument after the path breaks a suffix match on it. `comm` is the
    executable path as the kernel knows it — on macOS the full path — and it
    is readable whenever the process is. An instance is counted on EITHER;
    the mode is read from argv when argv is readable.

    None rather than an empty list on failure: an unanswerable question must
    not become "nothing is running", which is the answer that leads to
    launching a second instance on top of a live one.
    """
    if platform.system().lower() == "windows":
        # `tasklist` prints no command line, so the flag is invisible there.
        # The readers below do print it, which is what makes headless
        # detection possible on Windows at all.
        #
        # Decoded explicitly: `text=True` alone decodes with the locale
        # codepage, which raises UnicodeDecodeError on a byte cp1252 has no
        # mapping for — and this read is the input to the second-instance
        # guard, so it must fail to "cannot tell", never to an exception.
        # ASCII is byte-identical under both codecs, so the matching this
        # feeds is unchanged; what these readers emit for a non-ASCII install
        # path on a non-English Windows is not something we can verify here.
        for reader, parse in WINDOWS_PROCESS_READERS:
            try:
                out = subprocess.run(
                    reader, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=10, check=False,
                )
            except Exception:
                continue  # this reader is unusable here; try the next one
            if out.returncode != 0 and not (out.stdout or "").strip():
                continue
            return parse(out.stdout or "")
        return None

    comm_lines = _run_ps("pid=,comm=")
    args_lines = _run_ps("pid=,args=")
    if comm_lines is None and args_lines is None:
        return None
    rows: Dict[int, Dict[str, Optional[str]]] = {}
    for index, line in enumerate(comm_lines or []):
        pid, comm = _split_pid(line, index)
        rows.setdefault(pid, {"pid": pid, "comm": None, "args": None})["comm"] = comm
    for index, line in enumerate(args_lines or []):
        pid, args = _split_pid(line, index)
        rows.setdefault(pid, {"pid": pid, "comm": None, "args": None})["args"] = args
    return list(rows.values())


def _process_lines() -> Optional[List[str]]:
    """Argument vectors of every process, kept for callers that read only argv."""
    table = _process_table()
    if table is None:
        return None
    return [row["args"] for row in table if row["args"] is not None]


def _matches_pattern(executable: str) -> bool:
    """Does this bare executable path name a Resolve application?"""
    if _NIX_EXECUTABLE.fullmatch(executable):
        return True
    return _fold(executable).endswith(tuple(_fold(pattern) for pattern in RESOLVE_PROCESS_PATTERNS))


def _fold(path: str) -> str:
    """Windows file names ignore case; the other platforms are matched as written."""
    return path.lower() if platform.system().lower() == "windows" else path


def _is_resolve_command(line: str) -> bool:
    r"""Is this command line a Resolve *executable*, not merely a mention of one?

    A plain substring test matches any process whose command line happens to
    contain the path — including a shell running a script that references it.
    Observed: a `zsh -c '... /Applications/DaVinci Resolve/.../Resolve -nogui ...'`
    was counted as a second Resolve instance, which made `instances` wrong and
    made a launch refuse with "a Resolve is running in the other mode".

    A real Resolve command line is the executable path, optionally followed by
    flags. So strip trailing flag tokens and require what remains to *end* with
    the pattern. That survives the spaces in "DaVinci Resolve.app" (no splitting
    on whitespace) while rejecting a path buried mid-command.

    Windows quotes that path. WMIC prints the executable wrapped in double
    quotes whenever it contains spaces, which the default install path always
    does (`"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe"`),
    so the line ends in `"` and `endswith("Resolve.exe")` was false on every
    stock Windows machine — `runtime_mode` reported nothing running while the
    same server was driving that very instance, and the second-instance guard
    in `get_resolve()` lost its input. Reported in #150. A leading quote means
    the executable is exactly what sits inside the first quoted span; anything
    after the closing quote is arguments, and the flag loop never sees it.
    """
    executable = _executable_from_line(line)
    # " /" means another program came first (`strace /opt/resolve/bin/resolve`).
    return " /" not in executable and _matches_pattern(executable)


def _headless_flag(line: str) -> bool:
    """Is the headless switch an argument of its own, after the executable?"""
    executable = _executable_from_line(line)
    arguments = line[line.find(executable) + len(executable):]
    return HEADLESS_FLAG in (token.strip('"') for token in arguments.split())


def _executable_from_line(line: str) -> str:
    """The executable path from a command line, with argument tokens removed.

    Split out of `_is_resolve_command` so the install-location lookup below
    agrees with the "is this Resolve" test about where the path ends. See that
    function's docstring for why the quoting and flag-stripping rules are these.
    """
    text = line.strip()
    if text.startswith('"'):
        close = text.find('"', 1)
        if close > 1:
            return text[1:close]
    nix = _NIX_EXECUTABLE.match(text)
    if nix:
        return nix.group(0)
    # A launch ARGUMENT after the path — a project file, most likely — is not a
    # flag, so the flag-stripping loop below leaves it attached and the suffix
    # test fails. If the line STARTS with a path that ends in a Resolve pattern
    # at a token boundary, that path is the executable, whatever follows it.
    # The prefix must contain no quote (a launcher quoting the path) and no
    # flag token (`/bin/sh -c /opt/resolve/bin/resolve` names Resolve without
    # being it), which keeps the "mere mention" cases out.
    for pattern in RESOLVE_PROCESS_PATTERNS:
        folded, pattern = _fold(text), _fold(pattern)
        cut = folded.find(pattern)
        while cut != -1:
            end = cut + len(pattern)
            prefix = text[:end]
            at_boundary = end == len(text) or text[end].isspace()
            if at_boundary and '"' not in prefix and " -" not in prefix:
                return prefix
            cut = folded.find(pattern, cut + 1)
    while True:
        stripped = text.rstrip()
        cut = stripped.rfind(" -")
        if cut == -1:
            break
        candidate = stripped[:cut].rstrip()
        # Only treat the tail as a flag if dropping it still leaves a plausible
        # path; otherwise a directory named " -something" would be eaten.
        if not candidate:
            break
        text = candidate
    return text


def _argv_unreadable(args: Optional[str]) -> bool:
    """ps prints `(name)` when the kernel will not hand over the argument vector."""
    if args is None:
        return True
    text = args.strip()
    return text.startswith("(") and text.endswith(")")


def _resolve_rows() -> Optional[List[Dict[str, Optional[str]]]]:
    """Process-table rows that are a running Resolve application."""
    table = _process_table()
    if table is None:
        return None
    matched = []
    for row in table:
        args = row.get("args")
        comm = row.get("comm")
        by_args = args is not None and not _argv_unreadable(args) and _is_resolve_command(args)
        by_comm = comm is not None and _matches_pattern(comm.strip())
        if by_args or by_comm:
            matched.append(row)
    # On its own the monitor still counts: Resolve may be starting or quitting, and
    # "nothing is running" is the answer that launches a second one.
    applications = [row for row in matched if (row.get("comm") or "").strip() != _LINUX_MONITOR]
    return applications or matched


def resolve_processes() -> Optional[List[str]]:
    """Command lines of running Resolve applications, or None if undeterminable.

    A row whose argv is unreadable reports its executable path instead, so a
    caller still sees WHICH Resolve is up even when it cannot see how it was
    started.
    """
    rows = _resolve_rows()
    if rows is None:
        return None
    return [row["args"] if not _argv_unreadable(row.get("args")) else (row.get("comm") or "")
            for row in rows]


#: Where the scripting library sits relative to the Resolve executable. The
#: library ships *inside* the application, so the running executable's own path
#: is the only locator that is right by construction — every hardcoded install
#: root is a guess about where the user chose to put Resolve.
_LIB_RELATIVE_TO_EXECUTABLE = {
    "windows": ("fusionscript.dll",),
    "darwin": ("../Libraries/Fusion/fusionscript.so",),
    "linux": (
        "../libs/Fusion/fusionscript.so",
        "../libs/fusionscript.so",
        "fusionscript.so",
    ),
}


def _our_rows(rows: List[Dict[str, Optional[str]]]) -> List[Dict[str, Optional[str]]]:
    """The rows whose process the current user runs; a row of unknown owner is left out.

    Windows has no owner column to read. There, a process of another account
    withholds its command line from an ordinary user, so a row without one is
    left out. An elevated server can read every account's, and is not covered.
    """
    if platform.system().lower() == "windows" or not hasattr(os, "getuid"):
        return [row for row in rows if not _argv_unreadable(row.get("args"))]
    owners = dict(_split_pid(line, index) for index, line in enumerate(_run_ps("pid=,uid=") or []))
    return [row for row in rows if str(owners.get(row["pid"], "")).strip() == str(os.getuid())]


def running_resolve_lib() -> Optional[str]:
    """Scripting library of the *running* Resolve, or None.

    Blackmagic's own `DaVinciResolveScript.py` falls back to one hardcoded
    install path per platform, and this project's defaults mirror it. A Resolve
    installed anywhere else — a second drive, an external volume, a custom
    directory — is therefore invisible to both, and the failure is silent: the
    module imports, the DLL behind it does not load, and the user is told the
    edition or the preference is at fault.

    The running process settles it without guessing, but only one the current
    user runs: the library is loaded into this process, and any account can run
    something called Resolve. The library found must also pass the owner check
    in `install_trust`.

    Returns None when nothing is running, the process list is unavailable, or
    the derived path does not exist; callers keep their existing defaults in
    that case.
    """
    rows = _resolve_rows()
    if not rows:
        return None
    suffixes = _LIB_RELATIVE_TO_EXECUTABLE.get(platform.system().lower(), ())
    for row in _our_rows(rows):
        line = row["args"] if not _argv_unreadable(row.get("args")) else (row.get("comm") or "")
        executable_dir = os.path.dirname(_executable_from_line(line))
        if not executable_dir:
            continue
        for suffix in suffixes:
            candidate = os.path.normpath(
                os.path.join(executable_dir, *suffix.split("/"))
            )
            if os.path.isfile(candidate) and may_load(candidate, "RESOLVE_SCRIPT_LIB"):
                return candidate
    return None


def runtime_mode() -> Dict[str, Any]:
    """`{running, headless, instances, command_lines, determinable}`.

    `headless` is None whenever it cannot be established — nothing running, or
    the process list unavailable. Callers must not read None as False; a wrong
    "it has a UI" is what makes an agent wait for a dialog that will never open.
    """
    rows = _resolve_rows()
    if rows is None:
        return {
            "determinable": False,
            "running": None,
            "headless": None,
            "instances": None,
            "command_lines": [],
        }
    if not rows:
        return {
            "determinable": True,
            "running": False,
            "headless": None,
            "instances": 0,
            "command_lines": [],
        }
    readable = [row["args"] for row in rows if not _argv_unreadable(row.get("args"))]
    # Any headless instance makes the reachable one headless: only one Resolve
    # can hold the singleton, so a second is a conflict to report rather than
    # a mode to average. An instance counted on its executable path alone has
    # an argv this process cannot read, so unless another instance shows the
    # flag the mode is UNKNOWN — None, never False: a wrong "it has a UI" is
    # what makes an agent wait for a dialog that will never open.
    headless: Optional[bool] = any(_headless_flag(line) for line in readable)
    if not headless and len(readable) < len(rows):
        headless = None
    return {
        "determinable": True,
        "running": True,
        "headless": headless,
        "instances": len(rows),
        "command_lines": [row["args"] if not _argv_unreadable(row.get("args"))
                          else (row.get("comm") or "") for row in rows],
    }


def is_headless() -> Optional[bool]:
    """True, False, or None when it cannot be determined."""
    return runtime_mode()["headless"]


def prefers_headless(env: Optional[Dict[str, str]] = None) -> bool:
    """Should an auto-launch start Resolve without a UI?"""
    source = env if env is not None else os.environ
    return str(source.get(ENV_PREFER_HEADLESS, "")).strip().lower() in ("1", "true", "yes", "on")


def running_pids() -> Optional[set]:
    """Process ids of the running Resolves, or None when the list cannot be read."""
    rows = _resolve_rows()
    return None if rows is None else {row["pid"] for row in rows}


def relaunch_command() -> Optional[List[str]]:
    """The argv that starts the running Resolve's install again in the same mode, or None.

    None unless exactly one Resolve runs, its row shows both the full path and the
    arguments, and it belongs to the current user: guessing could start another
    edition, or a window instead of a headless Resolve. Any account can run something
    called Resolve, so the file must also pass the owner check in `install_trust`.

    None on NixOS too: Resolve starts there through a wrapper that sets up its file
    system, and the running process shows only the program inside it.
    """
    rows = _resolve_rows()
    if not rows or len(rows) != 1 or not _our_rows(rows):
        return None
    line = rows[0].get("args")
    if _argv_unreadable(line):
        return None
    executable = _executable_from_line(line or "")
    if _NIX_EXECUTABLE.fullmatch(executable):
        return None
    if not os.path.isabs(executable) or not os.path.exists(executable) or distrust_reason(executable):
        return None
    if _headless_flag(line or ""):
        return [executable, HEADLESS_FLAG]
    bundle, inside, _ = executable.partition("/Contents/MacOS/")
    return ["open", bundle] if inside else [executable]


def launch_command(headless: bool) -> Optional[List[str]]:
    """The argv that starts Resolve in the requested mode, or None if not found.

    Headless *must* run the binary inside the bundle. `open -a` hands the
    argument list to LaunchServices, which starts the application normally and
    discards `-nogui` — you get a window and no error, which is the worst
    possible outcome for a batch job that is about to raise a modal nobody will
    see. Verified on macOS.
    """
    system = platform.system().lower()
    if system == "darwin":
        app = next((p for p in MACOS_RESOLVE_APPS if os.path.exists(p)), None)
        if app is None:
            return None
        if not headless:
            return ["open", app]
        return [os.path.join(app, "Contents", "MacOS", "Resolve"), HEADLESS_FLAG]
    if system == "windows":
        exe = r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe"
        if not os.path.exists(exe):
            return None
        return [exe, HEADLESS_FLAG] if headless else [exe]
    if system == "linux":
        exe = "/opt/resolve/bin/resolve"
        if not os.path.exists(exe):
            return None
        return [exe, HEADLESS_FLAG] if headless else [exe]
    return None


#: Where each platform keeps the user's `config.dat`. macOS verified on Studio
#: 19.1.3 and 21.x, which share this one file when both are installed. Windows
#: and Linux follow Blackmagic's documented layout and are unverified here; a
#: wrong guess only reads as "unknown", never as a wrong answer.
CONFIG_DAT_PATHS = {
    "darwin": ("~/Library/Preferences/Blackmagic Design/DaVinci Resolve/config.dat",),
    "windows": ("%APPDATA%/Blackmagic Design/DaVinci Resolve/Preferences/config.dat",),
    "linux": ("~/.local/share/DaVinciResolve/configs/config.dat",),
}

#: The External scripting preference as Resolve writes it. Only `1` (Local) is
#: established; a fresh config has no such key at all (docs/reference/headless-cli.md).
SCRIPTING_MODE_KEY = "System.Scripting.Mode"
SCRIPTING_MODE_LOCAL = "1"


def config_dat_path(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The `config.dat` the running Resolve reads, or None if none exists.

    BMD_RESOLVE_CONFIG_DIR wins when set: an isolated instance builds its own
    `config.dat` directly in that directory.
    """
    source = env if env is not None else os.environ
    override = str(source.get("BMD_RESOLVE_CONFIG_DIR", "")).strip()
    if override:
        candidates: tuple = (os.path.join(override, "config.dat"),)
    else:
        candidates = CONFIG_DAT_PATHS.get(platform.system().lower(), ())
    for raw in candidates:
        path = os.path.expanduser(os.path.expandvars(raw))
        if os.path.isfile(path):
            return path
    return None


def scripting_preference(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """`{path, value, local}` for the External scripting preference.

    `local` is True only when the file says `System.Scripting.Mode = 1`, False
    when the file was read and says anything else (including no key), and None
    when there is no file to read. None must not be read as False: "not set"
    sends the user to a preference that may already be right.

    This is what lets a refusal be told apart. With the preference already
    Local, a running Studio that will not answer needs a restart, not a trip to
    Preferences — observed on Studio 19.1.3, where the listener stayed bound on
    port 15000, refused every connection, and answered again after a relaunch
    with no setting changed.
    """
    path = config_dat_path(env)
    if path is None:
        return {"path": None, "value": None, "local": None}
    try:
        with open(path, "r", encoding="ascii", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return {"path": path, "value": None, "local": None}
    value = None
    for line in text.splitlines():
        key, sep, rest = line.partition("=")
        if sep and key.strip() == SCRIPTING_MODE_KEY:
            value = rest.strip()
    return {"path": path, "value": value, "local": value == SCRIPTING_MODE_LOCAL}


#: What an agent should do differently in each mode. Returned alongside the mode
#: so the advice travels with the fact, instead of living in a doc the agent has
#: to already know to read.
MODE_GUIDANCE = {
    True: (
        "Headless: NOT modal-immune — it cannot display a dialog but still tries "
        "to raise one, and the call then never returns. Measured: "
        "ProjectManager.SaveProject() on the never-saved 'Untitled Project' "
        "blocks forever headless where the GUI returns False. Guard every save "
        "with project_cleanup.save_project_if_safe. Capability is otherwise "
        "identical to the GUI across 238 probed observations, but that is a "
        "capability result, not a stability one: long renders, JPEG 2000/DCP "
        "decode and ProRes-in-MXF writes are untested, with a field report of "
        "crashes on write completion."
    ),
    False: (
        "GUI: a modal dialog can block any call until a human clicks it. Before "
        "LoadProject or CloseProject, save the outgoing project via "
        "project_cleanup.save_project_if_safe — SaveProject() returns False for "
        "the never-saved default 'Untitled Project', which is exactly the project "
        "that raises the prompt. Switching to headless does NOT avoid this; there "
        "the same call blocks forever instead."
    ),
    None: (
        "Mode unknown: assume a GUI is present and take the careful path around "
        "project switches."
    ),
}


def describe() -> Dict[str, Any]:
    """Mode plus the guidance that goes with it."""
    mode = runtime_mode()
    return {**mode, "guidance": MODE_GUIDANCE[mode["headless"]]}
