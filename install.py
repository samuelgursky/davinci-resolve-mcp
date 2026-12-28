#!/usr/bin/env python3
"""
DaVinci Resolve MCP Server — Universal Installer

Supports: macOS, Windows, Linux
Configures: Claude Desktop, Claude Code, Codex CLI, Cursor, VS Code (Copilot),
            Windsurf, Cline, Roo Code, Zed, Continue, OpenCode, and manual setup.

Usage:
    python install.py                  # Interactive mode
    python install.py --clients all    # Install all clients non-interactively
    python install.py --clients cursor,claude-desktop --no-venv
    python install.py --help
"""

import argparse
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

from src.utils.operator_settings import operator_context
from src.utils.update_check import (
    clear_update_prompt_preferences,
    check_for_updates,
    ignore_update_version,
    set_update_mode,
    snooze_update_prompt,
    update_prompt_decision,
)

# ─── Version ──────────────────────────────────────────────────────────────────

VERSION = "11.18.13"
# Only hard floor: mcp[cli] requires Python 3.10+. There is no upper bound —
# Resolve's scripting bridge loads into newer interpreters on recent builds
# (Python 3.14 verified against Resolve Studio 20.3.2). Older Resolve builds
# may fail to connect on 3.13+, but the connection check is the real signal,
# so we proceed with a heads-up rather than refusing to run.
SUPPORTED_PYTHON_MIN = (3, 10)
PYTHON_ABI_RISK_MIN = (3, 13)

# ─── Console encoding ─────────────────────────────────────────────────────────
# This installer prints box-drawing and check-mark glyphs. On Windows a console
# stdout carries them fine, but a *redirected* stdout falls back to the locale
# code page — cp1252 on a default Windows install — and the first '─' raises
# UnicodeEncodeError. It fires at the summary, after every client is already
# configured, so a successful install ends in a traceback and reads as a failed
# run. Reported in #150 against
# `npx davinci-resolve-mcp setup --clients manual 2>&1 | tail`.
#
# Only streams that cannot already carry the glyphs are touched, so a correctly
# configured console keeps its own encoding. 'replace' is belt-and-braces: no
# output path is worth a traceback.

_GLYPH_PROBE = "─→✓⊘•"

def _ensure_glyph_capable_stdio():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        encoding = getattr(stream, "encoding", None)
        if reconfigure is None or not encoding:
            continue
        try:
            _GLYPH_PROBE.encode(encoding)
            continue
        except (LookupError, UnicodeEncodeError):
            pass
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            try:
                reconfigure(errors="replace")
            except Exception:
                pass

_ensure_glyph_capable_stdio()

# ─── Colors (disabled on Windows cmd without ANSI support) ────────────────────

def _supports_color():
    if os.environ.get("NO_COLOR"):
        return False
    if platform.system() == "Windows":
        return os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM")
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

USE_COLOR = _supports_color()

def _c(code, text):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text

def green(t):  return _c("32", t)
def yellow(t): return _c("33", t)
def red(t):    return _c("31", t)
def bold(t):   return _c("1", t)
def dim(t):    return _c("2", t)
def cyan(t):   return _c("36", t)

# ─── Platform Detection ──────────────────────────────────────────────────────

SYSTEM = platform.system()  # Darwin, Windows, Linux

def is_mac():     return SYSTEM == "Darwin"
def is_windows(): return SYSTEM == "Windows"
def is_linux():   return SYSTEM == "Linux"

def platform_name():
    if is_mac():     return "macOS"
    if is_windows(): return "Windows"
    if is_linux():   return "Linux"
    return SYSTEM


def is_supported_python_version(version):
    major, minor = version[:2]
    return major == 3 and minor >= SUPPORTED_PYTHON_MIN[1]


def is_abi_risk_python_version(version):
    major, minor = version[:2]
    return major == 3 and minor >= PYTHON_ABI_RISK_MIN[1]


def format_python_version(version):
    return ".".join(str(part) for part in version[:3])


def python_requirement_text():
    return f"Python {SUPPORTED_PYTHON_MIN[0]}.{SUPPORTED_PYTHON_MIN[1]} or newer"


_ABI_NOTE_PRINTED = False


def print_abi_risk_note_once(version, label="Python"):
    """Emit the 3.13+ heads-up at most once per installer run."""
    global _ABI_NOTE_PRINTED
    if _ABI_NOTE_PRINTED:
        return
    _ABI_NOTE_PRINTED = True
    print(f"  {yellow(label + ':')} {python_abi_risk_note(version)}")


def python_abi_risk_note(version):
    return (
        f"Using Python {format_python_version(version)}. Verified working on recent "
        f"Resolve builds (Studio 20.3.2). If Resolve fails to connect "
        f"(scriptapp(\"Resolve\") returns None), install Python 3.10-3.12 and re-run "
        f"with it, e.g.: python3.12 install.py"
    )


def python_fix_hint():
    return (
        "  How to fix:\n"
        "    - Install Python 3.12 (the lowest-risk version for Resolve), e.g.:\n"
        "        macOS:   brew install python@3.12   (or: pyenv install 3.12)\n"
        "        Linux:   pyenv install 3.12          (or your distro's python3.12 package)\n"
        "        Windows: install Python 3.12 from python.org\n"
        "    - Re-run with that interpreter, e.g.:  python3.12 install.py"
    )


def _version_for_python(python_path):
    script = (
        "import sys; "
        "print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"
    )
    result = subprocess.run(
        [str(python_path), "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        output = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(output or f"{python_path} exited with code {result.returncode}")
    parts = result.stdout.strip().split(".")
    if len(parts) < 2:
        raise RuntimeError(f"could not parse Python version from {python_path!s}")
    return tuple(int(part) for part in parts[:3])


def require_supported_python(python_path, label="Python"):
    try:
        version = _version_for_python(python_path)
    except Exception as exc:
        print(f"  {red(label + ':')} Could not inspect {python_path}: {exc}")
        sys.exit(1)
    if not is_supported_python_version(version):
        print(
            f"  {red(label + ':')} {python_requirement_text()} is required "
            f"(the MCP SDK needs 3.10+); found {format_python_version(version)} "
            f"at {python_path}"
        )
        print(python_fix_hint())
        sys.exit(1)
    if is_abi_risk_python_version(version):
        print_abi_risk_note_once(version, label)
    return version


def require_current_python(label="Python"):
    version = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    if not is_supported_python_version(version):
        print(
            f"  {red(label + ':')} {python_requirement_text()} is required "
            f"(the MCP SDK needs 3.10+); current interpreter is "
            f"{format_python_version(version)} at {sys.executable}"
        )
        print(python_fix_hint())
        sys.exit(1)
    if is_abi_risk_python_version(version):
        print_abi_risk_note_once(version, label)
    return version

# ─── Resolve Path Detection ──────────────────────────────────────────────────

RESOLVE_PATHS = {
    "Darwin": {
        # The Library scripting dir is what the installer writes. The Mac App
        # Store builds never create it; their API lives inside the bundle.
        # Installer first, then App Store Studio, then the free App Store app,
        # so a machine with more than one keeps the installer.
        "api": [
            "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Resources/Developer/Scripting",
            "/Applications/DaVinci Resolve Studio.app/Contents/Resources/Developer/Scripting",
            "/Applications/DaVinci Resolve.app/Contents/Resources/Developer/Scripting",
        ],
        "lib": [
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
            "/Applications/DaVinci Resolve Studio.app/Contents/Libraries/Fusion/fusionscript.so",
            "/Applications/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
        ],
        "app": [
            "/Applications/DaVinci Resolve/DaVinci Resolve.app",
            "/Applications/DaVinci Resolve Studio.app",
            "/Applications/DaVinci Resolve.app",
        ],
    },
    "Windows": {
        "api": [
            r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting",
            r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Developer\Scripting",
        ],
        "lib": [
            r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
        ],
        "app": [
            r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe",
        ],
    },
    "Linux": {
        "api": [
            "/opt/resolve/Developer/Scripting",
            "/opt/resolve/libs/Fusion/Developer/Scripting",
            "/home/{user}/.local/share/DaVinciResolve/Developer/Scripting",
        ],
        "lib": [
            "/opt/resolve/libs/Fusion/fusionscript.so",
            "/opt/resolve/bin/fusionscript.so",
        ],
        "app": [
            "/opt/resolve/bin/resolve",
        ],
    },
}


def find_resolve_paths():
    """Auto-detect DaVinci Resolve installation paths."""
    candidates = RESOLVE_PATHS.get(SYSTEM, RESOLVE_PATHS["Linux"])
    username = os.environ.get("USER", os.environ.get("USERNAME", ""))

    # What is written into a client's config is loaded from then on as the user's
    # own choice, so a place found here has to pass the check the server makes.
    from src.utils.install_trust import may_load
    from src.utils.platform import may_import_from

    # An explicit override wins over the default locations: on a machine with
    # two installs it is the only way to say which one is meant.
    env_api = os.environ.get("RESOLVE_SCRIPT_API")
    env_lib = os.environ.get("RESOLVE_SCRIPT_LIB")
    api_path = env_api if env_api and os.path.isdir(env_api) else None
    lib_path = env_lib if env_lib and os.path.isfile(env_lib) else None

    for p in candidates["api"] if api_path is None else ():
        expanded = p.replace("{user}", username)
        if os.path.isdir(expanded) and may_import_from(expanded):
            api_path = expanded
            break

    for p in candidates["lib"] if lib_path is None else ():
        expanded = p.replace("{user}", username)
        if os.path.isfile(expanded) and may_load(expanded, "RESOLVE_SCRIPT_LIB"):
            lib_path = expanded
            break

    if lib_path is None:
        # The literal candidates above only cover a default install, so ask
        # where Resolve actually is. Skipping this is what wrote an empty
        # RESOLVE_SCRIPT_LIB into working configs and left the server importing
        # a DLL that was never there.
        #
        # Narrow except: an ImportError here means the helper is absent, which
        # is a real answer. Anything else raised *inside* discovery is a defect
        # and must not be laundered into "no library found".
        try:
            from src.utils.platform import discover_scripting_lib
        except ImportError:
            discover_scripting_lib = None
        lib_path = discover_scripting_lib() if discover_scripting_lib else None

    if api_path is None:
        # The same for the scripting directory: the table names the default
        # layouts, and the server's own lookup also follows the library to
        # wherever this install keeps the rest.
        try:
            from src.utils.platform import discover_scripting_api
        except ImportError:
            discover_scripting_api = None
        api_path = discover_scripting_api(lib_path=lib_path) if discover_scripting_api else None

    return api_path, lib_path


def check_resolve_running():
    """Check if DaVinci Resolve is currently running."""
    try:
        if is_mac():
            result = subprocess.run(
                ["pgrep", "-f", "DaVinci Resolve"],
                capture_output=True, text=True
            )
            return result.returncode == 0
        elif is_windows():
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Resolve.exe"],
                capture_output=True, text=True
            )
            return "Resolve.exe" in result.stdout
        else:  # Linux
            result = subprocess.run(
                ["pgrep", "-f", "resolve"],
                capture_output=True, text=True
            )
            return result.returncode == 0
    except Exception:
        return False

# ─── MCP Client Definitions ──────────────────────────────────────────────────

def home():
    return Path.home()

def _folder_variable(name, default):
    """The folder an environment variable names, or `default`.

    Set but empty means unset, and a relative value would put a client's config
    in whatever directory setup happened to be started from.
    """
    value = Path(os.environ.get(name) or default).expanduser()
    return value if value.is_absolute() else Path(default)

def appdata():
    """Windows %APPDATA% equivalent."""
    return _folder_variable("APPDATA", home() / "AppData" / "Roaming")

def localappdata():
    """Windows %LOCALAPPDATA% equivalent."""
    return _folder_variable("LOCALAPPDATA", home() / "AppData" / "Local")

def windows_claude_desktop_config():
    """Resolve the Claude Desktop config path on Windows, MSIX-aware (issue #93).

    Claude Desktop for Windows ships as an MSIX package (even when downloaded
    from the official website, not the Store). MSIX filesystem virtualization
    redirects the app's %APPDATA% reads/writes into a per-package container,
    so the app actually uses:

        %LOCALAPPDATA%\\Packages\\Claude_<publisherhash>\\LocalCache\\Roaming\\Claude\\

    A config written to the documented %APPDATA%\\Claude\\ location is invisible
    to the app -- the server silently never appears. Prefer the containerized
    path whenever a Claude MSIX package directory with that structure exists;
    fall back to %APPDATA%\\Claude\\ otherwise. The publisher-hash suffix is
    globbed rather than hard-coded so a re-signed package still matches.
    """
    packages = localappdata() / "Packages"
    try:
        candidates = sorted(packages.glob("Claude_*"))
    except OSError:
        candidates = []
    for pkg in candidates:
        virtual = pkg / "LocalCache" / "Roaming" / "Claude"
        if virtual.is_dir():
            return virtual / "claude_desktop_config.json"
    return appdata() / "Claude" / "claude_desktop_config.json"

def xdg_config():
    """Linux XDG_CONFIG_HOME or default."""
    return _folder_variable("XDG_CONFIG_HOME", home() / ".config")

def codex_config():
    """OpenAI Codex CLI config path (issue #39).

    Codex keeps everything under ``$CODEX_HOME`` (default ``~/.codex``) and its
    config is TOML, not JSON -- which is why the JSON-only installer skipped it
    and users found no ``davinci-resolve`` entry after a successful install.
    ``scripts/doctor.py`` already probes this exact path.
    """
    return _folder_variable("CODEX_HOME", home() / ".codex") / "config.toml"

def vscode_global_storage():
    """VS Code global storage path per platform."""
    if is_mac():
        return home() / "Library" / "Application Support" / "Code" / "User" / "globalStorage"
    elif is_windows():
        return appdata() / "Code" / "User" / "globalStorage"
    else:
        return xdg_config() / "Code" / "User" / "globalStorage"


def antigravity_config():
    """Antigravity's MCP config path, resolved by what is on disk (issue #159).

    Two contributors report two different locations and neither is verifiable
    from here: 85afe82 added ~/.gemini/antigravity/mcp_config.json, and #159
    reports ~/.gemini/config/mcp_config.json, with ~/.gemini/antigravity/ being
    runtime state (logs, crash reports, brain state). Swapping one unverifiable
    path for the other is a coin flip that breaks it for whoever was right, and
    this repo has already been bitten by a documented-but-decoy config path
    (Claude Desktop MSIX, issue #93).

    So probe instead of choosing. ~/.gemini/config/ is checked first because
    the installer has never written there — if that file exists, something else
    created it, which is real evidence. ~/.gemini/antigravity/mcp_config.json
    may exist merely because an earlier run of this installer put it there.
    With neither present, fall back to ~/.gemini/config/ as #159 documents.
    """
    candidates = (
        home() / ".gemini" / "config" / "mcp_config.json",
        home() / ".gemini" / "antigravity" / "mcp_config.json",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


# Each client entry:
#   id, name, config_path_fn, config_key, merge_strategy, notes
# config_path_fn returns the path; config_key is the JSON key wrapping the server entry
# merge_strategy: "merge" = add to existing JSON; "create" = create if not exists

MCP_CLIENTS = [
    {
        "id": "antigravity",
        "name": "Antigravity",
        "get_path": antigravity_config,
        "config_key": "mcpServers",
        "notes": "Google's agentic AI coding assistant (VS Code fork)",
    },
    {
        "id": "claude-desktop",
        "name": "Claude Desktop",
        "get_path": lambda: {
            "Darwin":  home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            "Windows": windows_claude_desktop_config(),
            "Linux":   xdg_config() / "Claude" / "claude_desktop_config.json",
        }.get(SYSTEM),
        "config_key": "mcpServers",
        "notes": "Anthropic's desktop app for Claude",
    },
    {
        "id": "claude-code",
        "name": "Claude Code",
        "get_path": lambda: Path.cwd() / ".mcp.json",
        "config_key": "mcpServers",
        "project_scoped": True,
        "notes": "Project-scoped config (committed to repo)",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "get_path": lambda: {
            "Darwin":  home() / ".cursor" / "mcp.json",
            "Windows": home() / ".cursor" / "mcp.json",
            "Linux":   home() / ".cursor" / "mcp.json",
        }.get(SYSTEM),
        "config_key": "mcpServers",
        "notes": "AI-native code editor (VS Code fork)",
    },
    {
        "id": "vscode",
        "name": "VS Code (GitHub Copilot)",
        "get_path": lambda: Path.cwd() / ".vscode" / "mcp.json",
        "config_key": "servers",
        "project_scoped": True,
        "notes": "Workspace-scoped config for Copilot agent mode",
    },
    {
        "id": "windsurf",
        "name": "Windsurf",
        "get_path": lambda: {
            "Darwin":  home() / ".codeium" / "windsurf" / "mcp_config.json",
            "Windows": appdata() / "windsurf" / "mcp_settings.json",
            "Linux":   home() / ".codeium" / "windsurf" / "mcp_config.json",
        }.get(SYSTEM),
        "config_key": "mcpServers",
        "notes": "Codeium's AI code editor",
    },
    {
        "id": "cline",
        "name": "Cline",
        "get_path": lambda: vscode_global_storage() / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
        "config_key": "mcpServers",
        "notes": "AI coding assistant (VS Code extension)",
    },
    {
        "id": "roo-code",
        "name": "Roo Code",
        "get_path": lambda: vscode_global_storage() / "rooveterinaryinc.roo-cline" / "settings" / "mcp_settings.json",
        "config_key": "mcpServers",
        "notes": "Autonomous AI coding assistant (VS Code extension)",
    },
    {
        "id": "zed",
        "name": "Zed",
        "get_path": lambda: {
            "Darwin":  home() / ".config" / "zed" / "settings.json",
            "Windows": None,  # Zed doesn't support Windows yet
            "Linux":   home() / ".config" / "zed" / "settings.json",
        }.get(SYSTEM),
        "config_key": "context_servers",
        "notes": "High-performance code editor (macOS/Linux only)",
    },
    {
        "id": "continue",
        "name": "Continue",
        "get_path": lambda: {
            "Darwin":  home() / ".continue" / "config.json",
            "Windows": home() / ".continue" / "config.json",
            "Linux":   home() / ".continue" / "config.json",
        }.get(SYSTEM),
        "config_key": "mcpServers",
        "notes": "Open-source AI code assistant",
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        # OpenCode uses ~/.config/opencode/opencode.json on every platform
        # (it also reads a project-root opencode.json, but the global file is
        # the safe default for an installer). See https://opencode.ai/docs/config/
        "get_path": lambda: home() / ".config" / "opencode" / "opencode.json",
        "config_key": "mcp",
        "notes": "AI coding agent (uses its own type/enabled/command-array format)",
    },
    {
        "id": "codex",
        "name": "Codex CLI",
        # Codex reads $CODEX_HOME/config.toml (default ~/.codex/config.toml) and
        # keys MCP servers under [mcp_servers.<name>]. TOML, not JSON (issue #39).
        "get_path": codex_config,
        "config_key": "mcp_servers",
        "format": "toml",
        "notes": "OpenAI's CLI agent (TOML config)",
    },
]

CLIENT_IDS = [c["id"] for c in MCP_CLIENTS]

# ─── Server Entry Builder ────────────────────────────────────────────────────

def get_python_base_install(python_path):
    """Resolve the base Python install used by the selected interpreter."""
    script = "import sys; print(sys.base_prefix or sys.prefix)"
    try:
        result = subprocess.run(
            [str(python_path), "-c", script],
            capture_output=True,
            text=True,
            timeout=5,
        )
        base_prefix = result.stdout.strip()
        if result.returncode == 0 and base_prefix:
            return base_prefix
    except Exception as exc:
        print(f"Warning: Could not query Python base prefix: {exc}")

    resolved = Path(python_path).resolve()
    if resolved.parent.name.lower() in {"scripts", "bin"}:
        return str(resolved.parent.parent)
    return str(resolved.parent)


def build_server_env(python_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Build the env block used by all generated stdio MCP configs.

    Keys whose value is empty are omitted rather than written as "". An empty
    `RESOLVE_SCRIPT_LIB` is worse than an absent one: it reads as configured in
    the config file, while `DaVinciResolveScript.py` treats it as unset and
    silently reverts to its own hardcoded install path — so a machine with
    Resolve elsewhere fails with a DLL-load error that names nothing useful.
    """
    api_value = str(api_path or "")
    lib_value = str(lib_path or "")
    env = {
        "RESOLVE_SCRIPT_API": api_value,
        "RESOLVE_SCRIPT_LIB": lib_value,
        "PYTHONPATH": str(Path(api_value) / "Modules") if api_value else "",
    }
    env = {key: value for key, value in env.items() if value}

    if system == "Windows":
        env["PYTHONHOME"] = str(python_home or get_python_base_install(python_path))

    host = os.environ.get("RESOLVE_SCRIPT_HOST")
    if host:
        env["RESOLVE_SCRIPT_HOST"] = host
        timeout = os.environ.get("RESOLVE_SCRIPT_TIMEOUT")
        if timeout:
            env["RESOLVE_SCRIPT_TIMEOUT"] = timeout

    return env


def build_server_entry(python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Build the standard MCP server config entry."""
    return {
        "command": str(python_path),
        "args": [str(server_path)],
        "env": build_server_env(python_path, api_path, lib_path, system=system, python_home=python_home),
    }


def build_zed_entry(python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Build Zed-specific server entry (different format)."""
    return {
        "command": {
            "path": str(python_path),
            "args": [str(server_path)],
        },
        "env": build_server_env(python_path, api_path, lib_path, system=system, python_home=python_home),
        "settings": {},
    }


def build_opencode_entry(python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Build OpenCode-specific server entry (issue #72).

    OpenCode's schema differs from the standard format in three ways: it wraps
    the entry in a ``"mcp"`` key, the interpreter and script are a single
    ``"command"`` array (no separate ``args``), and the environment block is
    ``"environment"`` rather than ``"env"``. It also expects ``type``/``enabled``
    discriminators. See https://opencode.ai/docs/mcp-servers/
    """
    return {
        "type": "local",
        "enabled": True,
        "command": [str(python_path), str(server_path)],
        "environment": build_server_env(python_path, api_path, lib_path, system=system, python_home=python_home),
    }


def _toml_basic_string(value):
    """Quote a value as a TOML basic string, escaping what TOML requires.

    Windows paths carry backslashes, which are escape characters inside a TOML
    basic string -- an unescaped ``C:\\Users\\...`` would either change meaning or
    make the whole config unparseable, taking every other MCP server down with it.
    """
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04X" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_key(name):
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else _toml_basic_string(name)


CODEX_TABLE_HEADER = "[mcp_servers.davinci-resolve]"

# Enough of TOML's grammar to find statements in a file without rewriting it.
# Names are matched with their quoting, because Codex writes tables such as
# [projects."/Users/me/film"]: one that is not recognised as a table looks like
# more of ours, and would be deleted with it.
_TOML_STRING = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*')"""
_TOML_KEY = rf"""(?:[A-Za-z0-9_-]+|{_TOML_STRING})"""
_TOML_DOTTED = rf"{_TOML_KEY}(?:\s*\.\s*{_TOML_KEY})*"
_TOML_HEADER = re.compile(rf"^\s*\[\[?\s*({_TOML_DOTTED})\s*\]\]?\s*(?:#.*)?$")
_TOML_ASSIGNMENT = re.compile(rf"^\s*({_TOML_DOTTED})\s*=(.*)$", re.S)

_CODEX_SERVER = ("mcp_servers", "davinci-resolve")


def build_codex_entry(python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Build the Codex server entry as data, before it is rendered to TOML."""
    return {
        "command": str(python_path),
        "args": [str(server_path)],
        "env": build_server_env(
            python_path, api_path, lib_path, system=system, python_home=python_home
        ),
    }


def render_codex_table(entry):
    """Render a Codex entry as a ``[mcp_servers.davinci-resolve]`` table.

    ``env`` goes in an inline table -- the shape ``codex mcp add`` writes.
    """
    lines = [CODEX_TABLE_HEADER, *_codex_launch_lines([entry["command"], *entry["args"]])]
    env = entry.get("env") or {}
    if env:
        lines.append(_codex_inline_env({key: _toml_basic_string(value) for key, value in env.items()}))
    return "\n".join(lines) + "\n"


def _codex_launch_lines(argv):
    args = ", ".join(_toml_basic_string(arg) for arg in argv[1:])
    return [f"command = {_toml_basic_string(argv[0])}", f"args = [{args}]"]


def _codex_inline_env(rendered):
    """``env = { ... }`` from values that are already TOML text."""
    return "env = { " + ", ".join(f"{_toml_key(key)} = {value}" for key, value in rendered.items()) + " }"


def build_codex_block(python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Render the Codex CLI ``[mcp_servers.davinci-resolve]`` table (issue #39).

    Codex's config is TOML, so this returns text rather than a dict.
    """
    entry = build_codex_entry(
        python_path, server_path, api_path, lib_path, system=system, python_home=python_home
    )
    return render_codex_table(entry)


def build_entry_for_client(client, python_path, server_path, api_path, lib_path, system=SYSTEM, python_home=None):
    """Return the server entry shaped for a specific client's config schema."""
    builders = {
        "zed": build_zed_entry,
        "opencode": build_opencode_entry,
    }
    builder = builders.get(client["id"], build_server_entry)
    return builder(python_path, server_path, api_path, lib_path, system=system, python_home=python_home)

# ─── Config File Operations ──────────────────────────────────────────────────

class ConfigParseError(Exception):
    """Existing config file has content but could not be parsed.

    Callers must NOT overwrite such a file -- doing so destroys the user's
    settings (issue #71).
    """


def _unquote_toml(text):
    """The string a TOML name or string literal stands for; None if unreadable."""
    if text.startswith("'"):
        return text[1:-1]
    if not text.startswith('"'):
        return text
    try:
        return json.loads(text, strict=False)
    except ValueError:
        return None  # an escape TOML has and JSON does not


def _toml_names(dotted):
    return tuple(_unquote_toml(part) for part in re.findall(_TOML_KEY, dotted))


def _toml_statement_starts(lines):
    """For each line, whether a statement can begin there.

    False inside a multi-line string or array, where text may look exactly like
    a table header or an assignment without being one.
    """
    string = re.compile(_TOML_STRING)
    starts = []
    quote = None  # the delimiter of an open multi-line string
    depth = 0
    for line in lines:
        fresh = quote is None and depth == 0
        starts.append(fresh)
        if fresh and _TOML_HEADER.match(line):
            continue
        i = 0
        while i < len(line):
            if quote:
                if quote == '"""' and line[i] == "\\":
                    i += 2
                elif line.startswith(quote, i):
                    quote = None
                    i += 3
                else:
                    i += 1
                continue
            if line.startswith(('"""', "'''"), i):
                quote = line[i:i + 3]
                i += 3
                continue
            found = string.match(line, i)
            if found:
                i = found.end()
                continue
            if line[i] == "#":
                break
            if line[i] in "[{":
                depth += 1
            elif line[i] in "]}":
                depth = max(0, depth - 1)
            i += 1
    return starts


def _toml_statements(lines):
    """Split into ``(table, names, lines)`` triples, in file order.

    ``table`` is the table a statement belongs to and ``names`` the full path it
    defines. A header has ``names == table``; comments and blank lines have
    ``names`` None.
    """
    starts = _toml_statement_starts(lines)
    statements = []
    table = ()
    i = 0
    while i < len(lines):
        end = i + 1
        while end < len(lines) and not starts[end]:
            end += 1
        header = _TOML_HEADER.match(lines[i])
        assignment = None if header else _TOML_ASSIGNMENT.match(lines[i])
        names = None
        if header:
            table = names = _toml_names(header.group(1))
        elif assignment:
            names = table + _toml_names(assignment.group(1))
        statements.append((table, names, lines[i:end]))
        i = end
    return statements


def _toml_value(statement):
    """The value text of an assignment, without comments outside its strings."""
    text = _TOML_ASSIGNMENT.match("\n".join(statement)).group(2)
    return re.sub(rf"({_TOML_STRING})|#[^\n]*", lambda m: m.group(1) or "", text).strip()


def _toml_string_list(text):
    """Decode an array of strings; None when it is anything else."""
    if not re.fullmatch(rf"\[\s*(?:{_TOML_STRING}\s*(?:,\s*{_TOML_STRING}\s*)*,?)?\s*\]", text):
        return None
    values = [_unquote_toml(part) for part in re.findall(_TOML_STRING, text)]
    return None if None in values else values


def _toml_inline_table(text):
    """``{key: value text}`` for a flat inline table; None when it is not one."""
    if not (text.startswith("{") and text.endswith("}")):
        return None
    pair = re.compile(rf"\s*({_TOML_KEY})\s*=\s*({_TOML_STRING}|[A-Za-z0-9_.+:-]+)\s*(?:,|$)")
    body = text[1:-1].strip()
    values = {}
    at = 0
    while at < len(body):
        found = pair.match(body, at)
        if not found:
            return None
        values[_unquote_toml(found.group(1))] = found.group(2)
        at = found.end()
    return None if None in values else values


def merge_codex_toml(existing_text, entry):
    """Splice a Codex server ``entry`` into an existing config, preserving the rest.

    This is a text-level merge on purpose: Python has no TOML writer in the
    standard library, and a parse-and-rewrite would silently strip the user's
    comments and formatting. An existing ``[mcp_servers.davinci-resolve]`` table
    has its launch command and our environment values replaced in place;
    otherwise the table is appended.

    Everything else in the entry is the user's and stays: Codex's own
    per-server knobs, extra environment variables and arguments, comments, and
    sub-tables. Hand-written Codex configs put per-tool approval modes in
    ``[mcp_servers.davinci-resolve.tools.<tool>]``, and an installer that dropped
    them would quietly widen what the agent may do without asking. An
    ``[mcp_servers.davinci-resolve.env]`` sub-table keeps its shape, since TOML
    rejects a file that spells the same key both ways.

    Raises :class:`ConfigParseError` when the entry is written in a form this
    splice cannot safely rewrite.
    """
    lines = existing_text.split("\n")
    if lines[-1] == "":
        lines.pop()
    statements = _toml_statements(lines)
    env_table = (*_CODEX_SERVER, "env")

    launch = {"command": "", "args": []}
    env = {}  # what is there now, as TOML value text
    for table, names, text in statements:
        if names is None or names == table:
            continue
        if names == _CODEX_SERVER[:1]:
            # TOML forbids extending an inline table, so no table header we
            # append could attach to this mcp_servers definition.
            raise ConfigParseError("mcp_servers is defined as an inline table, which cannot be extended")
        if names[:2] != _CODEX_SERVER:
            continue
        if table[:2] != _CODEX_SERVER:
            raise ConfigParseError("davinci-resolve is already defined as an inline or dotted key")
        value = _toml_value(text)
        if names == (*_CODEX_SERVER, "command"):
            launch["command"] = (_unquote_toml(value) if re.fullmatch(_TOML_STRING, value) else None) or ""
        elif names == (*_CODEX_SERVER, "args"):
            launch["args"] = _toml_string_list(value)
            if launch["args"] is None:
                raise ConfigParseError("its args are not a plain list of strings")
        elif names == env_table:
            inline = _toml_inline_table(value)
            if inline is None:
                raise ConfigParseError("its env is not a flat table of values")
            env.update(inline)
        elif names[:3] == env_table and len(names) == 4:
            env[names[3]] = value

    headers = {names for table, names, _ in statements if names is not None and names == table}
    argv = merge_launch([launch["command"], *launch["args"]], [entry["command"], *entry["args"]])
    ours = entry.get("env") or {}
    readable = {key: _unquote_toml(value) for key, value in env.items() if re.fullmatch(_TOML_STRING, value)}
    merged_env = merge_server_env({key: value for key, value in readable.items() if value is not None}, ours)
    rendered = {**env, **{key: _toml_basic_string(merged_env[key]) for key in ours}}

    launch_lines = _codex_launch_lines(argv)
    if rendered and env_table not in headers:
        launch_lines.append(_codex_inline_env(rendered))
    env_lines = [f"{_toml_key(key)} = {rendered[key]}" for key in ours]

    out = []
    for table, names, text in statements:
        if names == table == _CODEX_SERVER:
            out += text + launch_lines
        elif names == table == env_table:
            out += text + env_lines
        elif table == _CODEX_SERVER and names and names[2] in ("command", "args", "env"):
            continue  # written again above
        elif table == env_table and names and names[3] in ours:
            continue
        else:
            out += text
    if _CODEX_SERVER not in headers:
        if out and out[-1].strip():
            out.append("")
        out += [CODEX_TABLE_HEADER, *launch_lines]
    return "\n".join(out) + "\n"


def has_codex_entry(text):
    """Is davinci-resolve set up in this Codex config, however it is written?"""
    for table, names, statement in _toml_statements(text.split("\n")):
        if names is None:
            continue
        if names[:2] == _CODEX_SERVER:
            return True
        if names == _CODEX_SERVER[:1] and names != table and re.search(
                r'[{,]\s*["\']?davinci-resolve["\']?\s*[=.]', _toml_value(statement)):
            return True
    return False


def drop_codex_entry(text):
    """``text`` without the davinci-resolve server; everything else stays as written.

    Raises :class:`ConfigParseError` when the entry sits inside an inline table.
    """
    out, held = [], []
    for table, names, statement in _toml_statements(text.split("\n")):
        if names is None and table[:2] == _CODEX_SERVER:
            held += statement    # a comment here may introduce the next table
            continue
        if names is not None and names[:2] == _CODEX_SERVER:
            held = []
            continue
        out += held + statement
        held = []
    left = "\n".join(out + held)
    if has_codex_entry(left):
        raise ConfigParseError("davinci-resolve is part of an inline mcp_servers table")
    return left


def remove_codex_config(config_path):
    """Take our entry out of the Codex config. Returns (success, message)."""
    config_path = Path(config_path)
    parse_toml = getattr(_toml_loader(), "loads", None)
    try:
        text = config_path.read_text(encoding="utf-8")
        if not has_codex_entry(text):
            return True, "Nothing to remove (entry not present)."
        left = drop_codex_entry(text)
        if parse_toml:
            parse_toml(text)
            parse_toml(left)
        _write_config_text(config_path, left)
    except (OSError, ValueError, ConfigParseError) as exc:
        return False, f"{config_path} was left as it is ({exc}). Remove the davinci-resolve entry by hand."
    return True, f"Removed davinci-resolve from {config_path}"


def write_codex_config(config_path, entry, dry_run=False):
    """Write/merge the Codex TOML config. Returns (success, message)."""
    config_path = Path(config_path)

    try:
        existing_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing_text = ""
    except (OSError, UnicodeDecodeError) as exc:
        return False, (
            f"{config_path} could not be read ({exc}). Refusing to overwrite it — "
            f"add the entry manually (run with --clients manual)."
        )

    # If this interpreter can parse TOML, refuse to touch a file that is already
    # broken: same policy as the JSON clients (issue #71) — never rewrite a config
    # we cannot understand.
    parse_toml = getattr(_toml_loader(), "loads", None)
    if parse_toml and existing_text.strip():
        try:
            parse_toml(existing_text)
        except Exception as exc:
            return False, (
                f"{config_path} exists but is not valid TOML ({exc}). Refusing to "
                f"overwrite to avoid data loss. Add the "
                f'"{CODEX_TABLE_HEADER}" entry manually (run with --clients manual).'
            )

    try:
        merged = merge_codex_toml(existing_text, entry)
    except ConfigParseError as exc:
        return False, (
            f"{config_path}: {exc}. Refusing to edit it — update that entry "
            f"manually (run with --clients manual)."
        )

    if parse_toml:
        try:
            parse_toml(merged)
        except Exception as exc:  # pragma: no cover - guard against a bad splice
            return False, (
                f"Merged Codex config would not parse ({exc}); left {config_path} "
                f"untouched. Add the entry manually (run with --clients manual)."
            )

    if dry_run:
        kept = "Other settings already in this entry are kept.\n" if CODEX_TABLE_HEADER in existing_text else ""
        return True, f"Would write to {config_path}:\n{render_codex_table(entry)}{kept}"

    _write_config_text(config_path, merged)
    return True, str(config_path)


def _toml_loader():
    """Return a TOML reader module, or None on interpreters without one.

    ``tomllib`` is stdlib from Python 3.11; the project floor is 3.10, so the
    validation it enables is a bonus, not a requirement.
    """
    try:
        import tomllib

        return tomllib
    except ImportError:
        try:
            import tomli

            return tomli
        except ImportError:
            return None


def _strip_jsonc(text):
    """Best-effort strip of // and /* */ comments and trailing commas.

    Zed's ``settings.json`` (and several other clients) accept JSON-with-comments.
    Python's ``json`` module rejects those, so we strip them before parsing.
    The walk is string-aware, so a ``//`` or ``/*`` sequence inside a JSON
    string value is preserved.
    """
    out = []
    i = 0
    n = len(text)
    in_string = False
    escape = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    stripped = "".join(out)
    # Drop trailing commas before a closing brace/bracket — string-aware, so a
    # comma inside a string value (e.g. "a, }") is never touched. A prior regex
    # pass here was NOT string-aware and silently corrupted such values during a
    # JSONC merge (follow-up to the issue #71 fix).
    result = []
    i = 0
    n = len(stripped)
    in_string = False
    escape = False
    while i < n:
        ch = stripped[i]
        if in_string:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and stripped[j] in " \t\r\n":
                j += 1
            if j < n and stripped[j] in "}]":
                i += 1  # trailing comma: drop it
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def read_json(path):
    """Read a JSON/JSONC config file.

    Returns an empty dict when the file is absent or empty (safe to create).
    Raises :class:`ConfigParseError` when the file has content that cannot be
    parsed even after stripping JSONC comments and trailing commas -- callers
    must refuse to overwrite such a file, or they would wipe the user's
    existing settings (issue #71: Zed's settings.json ships with comments).
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}

    if not raw.strip():
        return {}

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    try:
        return json.loads(_strip_jsonc(raw))
    except json.JSONDecodeError as exc:
        raise ConfigParseError(str(exc)) from exc


def _write_text_atomically(path, text):
    """Replace `path` in one step, so a failure leaves the old file whole.

    Written beside the target under a name nobody can have planted, then
    renamed over it. Permissions of an existing file are kept.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(staged, "x", encoding="utf-8") as handle:
            handle.write(text)
        if path.exists():
            shutil.copymode(path, staged)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _write_config_text(path, text):
    """Write a client's config, keeping the previous one as ``<name>.backup``.

    The backup is renamed into place rather than copied onto its name: a link
    left there (a cloned project can carry one beside its .mcp.json) would
    otherwise have its target overwritten. The config itself may be a link,
    since people link dotfiles into place, so it is updated where it points.
    """
    path = Path(path)
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            return  # nothing to do, and the last real backup is worth keeping
        backup = path.with_suffix(path.suffix + ".backup")
        staged = backup.with_name(f"{backup.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(path, staged)
            os.replace(staged, backup)
        finally:
            staged.unlink(missing_ok=True)
    _write_text_atomically(os.path.realpath(path), text)


def write_json(path, data):
    """Write JSON to file, creating parent directories."""
    _write_config_text(path, json.dumps(data, indent=2) + "\n")


# ─── Merging into an entry that is already there ─────────────────────────────

_PYTHON_COMMAND = re.compile(r"python[\d.]*(?:\.exe)?", re.IGNORECASE)
_SERVER_SCRIPTS = {"server.py", "main.py", "resolve_mcp_server.py"}


def _last_part(path):
    return re.split(r"[\\/]", str(path))[-1]


def merge_launch(existing, new):
    """The installer's ``[python, server script]`` plus the arguments the user added.

    Arguments after the server script are the user's (``--full``), and so are
    interpreter options in front of it when the command was a Python. A command
    that does not run the script itself (``npx ...``) is replaced whole: its
    arguments belong to the other program.
    """
    python, server = (str(part) for part in new)
    scripts = _SERVER_SCRIPTS | {_last_part(server)}
    at = next((i for i, arg in enumerate(existing) if i and _last_part(arg) in scripts), None)
    if at is None:
        return [python, server]
    options = existing[1:at] if _PYTHON_COMMAND.fullmatch(_last_part(existing[0])) else []
    return [python, *map(str, options), server, *map(str, existing[at + 1:])]


def merge_server_env(existing, new):
    """`existing` with the installer's own variables refreshed from `new`."""
    merged = {**existing, **new}
    if new.get("PYTHONPATH") and existing.get("PYTHONPATH"):
        # A search path can carry the user's entries as well as ours. Only the
        # one an earlier setup wrote is dropped.
        previous = str(Path(existing.get("RESOLVE_SCRIPT_API") or "") / "Modules")
        theirs = [part for part in str(existing["PYTHONPATH"]).split(os.pathsep)
                  if part and part not in (previous, new["PYTHONPATH"])]
        merged["PYTHONPATH"] = os.pathsep.join([new["PYTHONPATH"], *theirs])
    return merged


def merge_server_entry(existing, new):
    """Refresh the installer's values in a client's server entry, keeping the rest.

    Handles the three shapes the clients use: ``command`` + ``args``, Zed's
    ``command: {path, args}`` and OpenCode's single ``command`` array.
    """
    if not isinstance(existing, dict):
        raise ConfigParseError("the existing davinci-resolve entry is not an object")
    merged = dict(existing)
    command = existing.get("command")
    if command is None:
        # It described a server reached over the network, which a client would
        # otherwise see alongside the command.
        for key in ("url", "serverUrl", "httpUrl", "headers", "type", "transport"):
            merged.pop(key, None)
    nested = command if isinstance(command, dict) else {}
    parts = [nested.get("args"), existing.get("args")]
    if any(part is not None and not isinstance(part, list) for part in parts):
        raise ConfigParseError("its args are not a list")
    argv = list(command) if isinstance(command, list) else [nested.get("path") or "" if nested else command or ""]
    for part in parts:
        argv += part or []

    shape = new["command"]
    if isinstance(shape, dict):
        launch = merge_launch(argv, [shape["path"], *shape["args"]])
        merged["command"] = {**nested, "path": launch[0], "args": launch[1:]}
        merged.pop("args", None)
    elif isinstance(shape, list):
        merged["command"] = merge_launch(argv, shape)
        merged.pop("args", None)
    else:
        launch = merge_launch(argv, [shape, *new["args"]])
        merged["command"], merged["args"] = launch[0], launch[1:]

    for key, value in new.items():
        if key in ("command", "args"):
            continue
        if key in ("env", "environment"):
            current = existing.get(key) or {}
            if not isinstance(current, dict):
                raise ConfigParseError(f"its {key} is not an object")
            merged[key] = merge_server_env(current, value)
        elif key in ("settings", "enabled"):
            merged.setdefault(key, value)  # the user's to change
        else:
            merged[key] = value
    return merged


def _kept_settings(existing, new):
    """Names, never values, of what a merge keeps: this is printed."""
    names = [key for key in existing if key not in new]
    for key in ("env", "environment"):
        if isinstance(existing.get(key), dict):
            names += [name for name in existing[key] if name not in new.get(key, {})]
    return names


def _leads_outside_project(config_path):
    return not Path(config_path).resolve().is_relative_to(Path.cwd().resolve())


def write_client_config(client, python_path, server_path, api_path, lib_path, dry_run=False):
    """Write or merge MCP config for a specific client. Returns (success, message)."""
    config_path = client["get_path"]()
    if config_path is None:
        return False, f"{client['name']} is not available on {platform_name()}"

    config_key = client["config_key"]

    # These live in whatever project setup was started from, which may be
    # someone else's. A link there must not decide which file gets written.
    if client.get("project_scoped") and _leads_outside_project(config_path):
        return False, (
            f"{config_path} is a link to a place outside this project. Refusing to write "
            f"through it. Replace the link with a file, or add the entry manually."
        )

    try:
        # Codex keeps its config in TOML, so it takes a text splice rather than
        # a JSON merge (issue #39).
        if client.get("format") == "toml":
            entry = build_codex_entry(python_path, server_path, api_path, lib_path)
            return write_codex_config(config_path, entry, dry_run=dry_run)
        # Build the server entry (some clients use a non-standard schema)
        server_entry = build_entry_for_client(client, python_path, server_path, api_path, lib_path)
        return _write_json_client_config(config_path, config_key, server_entry, dry_run)
    except (OSError, UnicodeDecodeError) as exc:
        return False, f"{config_path} could not be updated ({exc})"


def _write_json_client_config(config_path, config_key, server_entry, dry_run):
    # Read existing config and merge. If the file exists but cannot be parsed,
    # refuse to overwrite it -- silently replacing it would wipe the user's
    # settings (issue #71, especially Zed's commented settings.json).
    try:
        existing = read_json(config_path)
        if not isinstance(existing, dict):
            raise ConfigParseError("it is not a JSON object")
        servers = existing.get(config_key)
        if servers is None:
            servers = {}
        if not isinstance(servers, dict):
            raise ConfigParseError(f'"{config_key}" is not an object')
        current = servers.get("davinci-resolve")
        merged = server_entry if current is None else merge_server_entry(current, server_entry)
    except ConfigParseError as exc:
        return False, (
            f"{config_path} exists but could not be parsed ({exc}). "
            f"Refusing to overwrite to avoid data loss. Add the "
            f'"{config_key}" entry manually using the manual config output '
            f"(run with --clients manual)."
        )

    if dry_run:
        preview = {config_key: {"davinci-resolve": server_entry}}
        kept = _kept_settings(current, server_entry) if current else []
        note = f"\nKept from the existing entry: {', '.join(kept)}" if kept else ""
        return True, f"Would write to {config_path}:\n{json.dumps(preview, indent=2)}{note}"

    servers["davinci-resolve"] = merged
    existing[config_key] = servers
    write_json(config_path, existing)
    return True, str(config_path)


def build_advanced_entry(server_path, python_path=None):
    """Build the config entry for the optional 'davinci-resolve-advanced' server.

    This is the Node, beyond-the-scripting-API sibling (file/.drp/.drt/.drx
    authoring + conform + editorial, no live Resolve required). It ships in the
    same package as a second bin. Opt-in: include it only if you want the
    file-level tools alongside the live server.

    The Node server shells out to Python for the OFFLINE AAF reader (aaf_probe.py,
    pyaaf2). We pin AAF_PROBE_PYTHON to the project venv's interpreter — the same
    venv install.py installs pyaaf2 into — so AAF preview works out of the box
    instead of depending on whatever `python3` happens to be on PATH.

    The bin is only registered when this install can actually boot it. Pointing
    a client config at a bin whose module tree is absent produced issue #179:
    the process died with ERR_MODULE_NOT_FOUND before the MCP handshake and
    every client reported the same uninformative "subprocess closed stdout
    before responding". When the layout is incomplete we emit the npx form
    instead, which resolves the module and its deps from the npm cache.
    """
    project_dir = Path(server_path).resolve().parents[1]  # .../src/server.py -> repo root
    if not advanced_is_bootable(project_dir):
        return build_advanced_npx_entry(python_path)
    advanced_bin = project_dir / "bin" / "davinci-resolve-advanced-mcp.mjs"
    entry = {"command": resolve_node_command(), "args": [str(advanced_bin)]}
    if python_path:
        entry["env"] = {"AAF_PROBE_PYTHON": str(python_path)}
    return entry


def advanced_required_deps(project_dir):
    """Runtime deps the advanced server needs, read from its own manifest.

    resolve-advanced/package.json is the single source of truth — the same file
    `npm install` in that directory acts on, and the same list the advanced bin
    preflights against. Nothing here restates it.
    """
    manifest = Path(project_dir) / "resolve-advanced" / "package.json"
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            return list(json.load(fh).get("dependencies", {}).keys())
    except Exception:
        return []


def advanced_is_bootable(project_dir):
    """True when resolve-advanced/ and its Node deps are both present here."""
    project_dir = Path(project_dir)
    if not (project_dir / "resolve-advanced" / "server" / "index.mjs").is_file():
        return False
    required = advanced_required_deps(project_dir)
    if not required:
        return False
    # Deps live either in resolve-advanced/node_modules (what `npx
    # davinci-resolve-mcp setup` provisions in a managed install) or hoisted to
    # the package root (what a plain `npm install` of this package produces).
    for dep in required:
        local = project_dir / "resolve-advanced" / "node_modules" / dep
        hoisted = project_dir / "node_modules" / dep
        if not local.is_dir() and not hoisted.is_dir():
            return False
    return True


def _optional_node_deps(advanced):
    try:
        with open(advanced / "package.json", "r", encoding="utf-8") as fh:
            return list(json.load(fh).get("optionalDependencies", {}))
    except Exception:
        return []


def provision_advanced_node_deps(project_dir, dry_run=False):
    """Install resolve-advanced runtime deps when the tree is present and they are not.

    The live subtitle path imports those packages from this checkout. Registering
    the advanced server as an npx fallback does not install them for that path
    (issue #297). Returns a short status string and never raises: a missing npm
    must not abort the Python install.
    """
    project_dir = Path(project_dir)
    advanced = project_dir / "resolve-advanced"
    if not (advanced / "package.json").is_file():
        return "advanced server tree is not present"
    if advanced_is_bootable(project_dir):
        return "already installed"
    omit = ["--omit=dev", "--omit=optional"]
    if any((advanced / "node_modules" / name).is_dir() for name in _optional_node_deps(advanced)):
        omit.pop()  # npm would remove the optional packages the user added
    command = " ".join(["npm install", *omit])
    if dry_run:
        return f"would run {command}"
    npm = "npm.cmd" if platform.system() == "Windows" else "npm"
    try:
        result = subprocess.run(
            [npm, "install", *omit, "--no-audit", "--no-fund"],
            cwd=str(advanced),
            capture_output=True,
            text=True,
            # The control panel calls this while a request waits on it.
            timeout=600,
        )
    except FileNotFoundError:
        return f"npm was not found; from {advanced} run: {command}"
    except subprocess.TimeoutExpired:
        return f"npm install did not finish in 10 minutes. From {advanced} run: {command}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"exit {result.returncode}"
        return f"npm install failed: {tail}. From {advanced} run: {command}"
    if not advanced_is_bootable(project_dir):
        return f"npm install finished but Node dependencies are still missing. From {advanced} run: {command}"
    return "installed"


def advanced_optional_summary(project_dir):
    """One line naming the advanced features left off, and the command that adds them.

    The managed install omits optional npm dependencies on purpose; this line
    keeps that from being silent. Returns "" when nothing is missing.
    """
    try:
        if str(Path(project_dir)) not in sys.path:
            sys.path.insert(0, str(Path(project_dir)))
        from src.utils import advanced_optional
        info = advanced_optional.report(Path(project_dir))
    except Exception:
        return ""
    if not info.get("present") or not info.get("missing"):
        return ""
    return (f"not installed: {', '.join(info['missing'])} "
            f"(the advanced 'capabilities' tool says what each enables). "
            f"To add all: {info['install_all_optional']}")


def build_advanced_npx_entry(python_path=None):
    """Fallback advanced entry that runs from the npm package, not this tree.

    Slower to start (npx resolves the package first) but it always boots, which
    a managed-install bin path does not guarantee.
    """
    entry = {
        "command": "npx",
        "args": ["-y", "--package", f"davinci-resolve-mcp@{package_version()}",
                 "davinci-resolve-advanced-mcp"],
    }
    if python_path:
        entry["env"] = {"AAF_PROBE_PYTHON": str(python_path)}
    return entry


def package_version(default="latest"):
    """Version from package.json, for pinning the npx fallback."""
    manifest = Path(__file__).resolve().parent / "package.json"
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            return json.load(fh).get("version") or default
    except Exception:
        return default


# Node floor for the advanced server (package.json engines). Below it the
# pure-JS tools limp along while native-dep paths (better-sqlite3) die with a
# cryptic NODE_MODULE_VERSION mismatch — measured live when a client config's
# bare "node" resolved to an nvm v18 that a GUI app had on PATH.
NODE_MIN = (20, 9)


def _node_version(cmd):
    try:
        out = subprocess.run([cmd, "--version"], capture_output=True, text=True,
                             encoding="utf-8", timeout=10, check=False).stdout.strip()
        parts = out.lstrip("v").split(".")
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return None


def resolve_node_command():
    """Absolute path to a Node >= the floor, or bare "node" as a last resort.

    A bare "node" in a client config resolves against WHATEVER PATH the
    launching GUI app has — which on this machine meant an nvm v18 while the
    repo floor is 20.9. Pin the binary at install time instead: prefer the
    node on the installer's PATH if it meets the floor, else the newest
    nvm-managed node that does.
    """
    on_path = shutil.which("node")
    if on_path:
        ver = _node_version(on_path)
        if ver and ver >= NODE_MIN:
            return str(Path(on_path).resolve())
    # nvm-windows keeps its versions directly in %NVM_HOME%.
    nvm_home = os.environ.get("NVM_HOME") if is_windows() else None
    nvm_dir = Path(nvm_home) if nvm_home else Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates = []
        for d in nvm_dir.iterdir():
            node_bin = d / "node.exe" if nvm_home else d / "bin" / "node"
            if node_bin.exists():
                ver = _node_version(str(node_bin))
                if ver and ver >= NODE_MIN:
                    candidates.append((ver, str(node_bin)))
        if candidates:
            return max(candidates)[1]
    print(
        f"  {yellow('Node:')} no Node >= {NODE_MIN[0]}.{NODE_MIN[1]} found; writing a bare 'node' command. "
        "The advanced server will refuse to start under an older Node and name this fix."
    )
    return "node"


def generate_manual_config(python_path, server_path, api_path, lib_path):
    """Generate config snippets for manual setup."""
    entry = build_server_entry(python_path, server_path, api_path, lib_path)
    zed_entry = build_zed_entry(python_path, server_path, api_path, lib_path)
    opencode_entry = build_opencode_entry(python_path, server_path, api_path, lib_path)
    advanced = build_advanced_entry(server_path, python_path)

    # Standard snippet includes BOTH servers: the live Python server and the
    # optional Node 'advanced' server (file-level, no Resolve). Drop the
    # advanced entry if you only want live control.
    standard = json.dumps({"mcpServers": {
        "davinci-resolve": entry,
        "davinci-resolve-advanced": advanced,
    }}, indent=2)
    vscode_fmt = json.dumps({"servers": {
        "davinci-resolve": entry,
        "davinci-resolve-advanced": advanced,
    }}, indent=2)
    zed_fmt = json.dumps({"context_servers": {"davinci-resolve": zed_entry}}, indent=2)
    opencode_fmt = json.dumps({"mcp": {"davinci-resolve": opencode_entry}}, indent=2)
    codex_fmt = build_codex_block(python_path, server_path, api_path, lib_path).rstrip("\n")

    return standard, vscode_fmt, zed_fmt, opencode_fmt, codex_fmt

# ─── Virtual Environment ─────────────────────────────────────────────────────

def find_python():
    """Find the best Python 3 executable."""
    candidates = ["python3", "python"]
    for cmd in candidates:
        try:
            result = subprocess.run(
                [cmd, "--version"], capture_output=True, text=True
            )
            if result.returncode == 0 and "Python 3" in result.stdout:
                return cmd
        except FileNotFoundError:
            continue
    return None


def create_venv(venv_path):
    """Create a Python virtual environment."""
    print(f"\n  Creating virtual environment at {dim(str(venv_path))}...")
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv_path)],
        check=True, cwd=str(Path(venv_path).parent)
    )


def get_venv_python(venv_path):
    """Get the Python executable inside a venv."""
    if is_windows():
        return venv_path / "Scripts" / "python.exe"
    return venv_path / "bin" / "python"


def get_venv_pip(venv_path):
    """Get the pip executable inside a venv."""
    if is_windows():
        return venv_path / "Scripts" / "pip.exe"
    return venv_path / "bin" / "pip"


def supported_mcp_sdk(python_path):
    """Whether that interpreter has an MCP SDK src/server.py can run on.

    "import mcp" alone is no answer: it also succeeds on a 1.x too old for the
    server and on 2.x, which dropped the module the server is built on. The
    range is the one `install_dependencies` installs.
    """
    probe = "import importlib.metadata as m, mcp.server.fastmcp; print(m.version('mcp'))"
    try:
        # -I: not from the folder setup was started in, which may hold an mcp/ of its own.
        result = subprocess.run([str(python_path), "-I", "-c", probe], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    found = re.match(r"(\d+)\.(\d+)", (result.stdout or "").strip())
    return result.returncode == 0 and bool(found) and (1, 30) <= tuple(map(int, found.groups())) < (2, 0)


def set_aside_unusable_venv(venv_path, python_path, dry_run=False):
    """Move a venv whose Python cannot be used out of the way. True when it was.

    Happens after the Python it was built on is upgraded or removed. Setup is
    what every message tells the user to run then, so it has to get past it.
    Moved, not deleted: it may hold packages the user added.
    """
    try:
        usable = is_supported_python_version(_version_for_python(python_path))
    except subprocess.TimeoutExpired:
        return False  # a slow machine, not a broken venv
    except (OSError, RuntimeError, ValueError):
        usable = False
    if usable:
        return False
    if venv_path.is_symlink():
        print(f"  Venv:      {red('Not usable')}, and {venv_path} is a link. "
              f"Repair what it points to, or remove the link and re-run setup.")
        return False
    kept = venv_path.with_name(f"venv.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    if dry_run:
        print(f"  Venv:      {yellow('Not usable')} (would be moved to {kept.name} and rebuilt)")
        return True
    require_current_python("Virtual environment")
    venv_path.rename(kept)
    print(f"  Venv:      {yellow('Not usable')}; moved to {dim(str(kept))}")
    return True


def install_dependencies(venv_path, project_dir):
    """Install Python dependencies into the venv."""
    pip = get_venv_pip(venv_path)
    req_file = project_dir / "requirements.txt"

    print(f"  Installing dependencies...")

    # Install MCP SDK. The upper bound is load-bearing: SDK 2.0.0 restructured
    # the package and dropped `mcp.server.fastmcp`, which src/server.py imports.
    # requirements.txt carries the same constraint, but it is installed second —
    # pinning here too means we never download 2.x (and its httpx2 tree) only to
    # downgrade it, and the fix does not depend on install ordering. Lift both
    # together when server.py is ported to the 2.x layout.
    subprocess.run(
        [str(pip), "install", "-q", "mcp[cli]>=1.30,<2"],
        check=True, capture_output=True
    )

    # Install from requirements.txt if it exists
    if req_file.exists():
        subprocess.run(
            [str(pip), "install", "-q", "-r", str(req_file)],
            check=True, capture_output=True
        )

# ─── Connection Verification ─────────────────────────────────────────────────

#: Windows surfaces a hard access violation (STATUS_ACCESS_VIOLATION) as a
#: process exit code. Both spellings appear in the wild: the unsigned value and
#: the signed reading of the same 32 bits. The interpreter dies inside the
#: native library, so there is no traceback and no stderr to report — without
#: this translation the probe can only say "exited with code 3221225477",
#: which is the shape issue #158 was reported as.
WINDOWS_ACCESS_VIOLATION_CODES = (3221225477, -1073741819)


def _version_parts(version):
    """A `(major, minor, ...)` int tuple, or None if it cannot be read.

    `is_abi_risk_python_version` unpacks `version[:2]`, so handing it the string
    "3.13.3" yields `("3", ".")` and a quiet False — the interpreter most likely
    to have caused the crash would be reported as not at risk. Normalizing here
    means a caller cannot make that mistake by passing the obvious thing.
    """
    if version is None:
        return None
    if isinstance(version, str):
        try:
            return tuple(int(part) for part in version.split(".")[:3])
        except ValueError:
            return None
    try:
        return tuple(int(part) for part in tuple(version)[:3])
    except (TypeError, ValueError):
        return None


def access_violation_message(returncode, version=None):
    """Explain an access-violation exit, naming the ABI theory when it fits."""
    text = (
        "Python crashed with an access violation (0xC0000005) while loading "
        "Resolve's scripting library — no traceback is possible, the process "
        "was terminated by the OS."
    )
    parts = _version_parts(version)
    if parts is None or is_abi_risk_python_version(parts):
        text += (
            " This is the signature of a C ABI mismatch: recreate the venv on "
            "Python 3.10-3.12 (e.g. DAVINCI_RESOLVE_MCP_PYTHON=...\\python3.12.exe)."
        )
    else:
        text += " Check that RESOLVE_SCRIPT_LIB names the library from your Resolve install."
    return text


def verify_resolve_connection(python_path, api_path, lib_path):
    """Probe Resolve without exposing short-lived children to Fusion teardown.

    The persistent bridge is tried before Blackmagic's native scripting module.
    If direct scripting is genuinely required, the disposable child flushes its
    result and hard-exits after any native import attempt so fusionscript's
    background RemoteApp thread cannot race CPython finalization.
    """
    if not api_path:
        return False, "Resolve API path not found"

    env = {**os.environ, **build_server_env(python_path, api_path, lib_path)}
    modules_path = env["PYTHONPATH"]
    repo_root = str(Path(__file__).resolve().parent)
    test_script = textwrap.dedent(f"""\
        import os
        import sys
        sys.path.insert(0, {modules_path!r})
        sys.path.insert(0, {repo_root!r})
        native_import_attempted = False
        try:
            try:
                from src.utils.resolve_connection import connect_resolve
            except Exception:
                connect_resolve = None

            resolve = None
            if connect_resolve is not None:
                resolve = connect_resolve(None)

            if resolve is None:
                native_import_attempted = True
                import DaVinciResolveScript as dvr
                if connect_resolve is not None:
                    resolve = connect_resolve(dvr)
                else:
                    resolve = dvr.scriptapp('Resolve')

            if resolve:
                name = resolve.GetProductName()
                ver = resolve.GetVersionString()
                print(f"CONNECTED: {{name}} {{ver}}", flush=True)
            else:
                print("IMPORTED_OK: Module loads but Resolve not running or not responding", flush=True)
        except ImportError as e:
            print(f"IMPORT_ERROR: {{e}}", flush=True)
        except Exception as e:
            print(f"ERROR: {{e}}", flush=True)
        if native_import_attempted:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)
    """)

    process_timeout = 10.0
    configured_timeout = env.get("RESOLVE_SCRIPT_TIMEOUT")
    if configured_timeout:
        try:
            network_timeout = float(configured_timeout)
            if math.isfinite(network_timeout) and network_timeout > 0:
                process_timeout = max(process_timeout, network_timeout + 2)
        except ValueError:
            pass

    try:
        result = subprocess.run(
            [str(python_path), "-c", test_script],
            capture_output=True,
            text=True,
            timeout=process_timeout,
            env=env,
        )
        output = result.stdout.strip() or result.stderr.strip()
        if output.startswith("CONNECTED:"):
            return True, output.replace("CONNECTED: ", "")
        elif output.startswith("IMPORTED_OK:"):
            return True, "API module loaded (Resolve not running)"
        else:
            if result.returncode in WINDOWS_ACCESS_VIOLATION_CODES:
                try:
                    version = _version_for_python(python_path)
                except Exception:
                    version = None
                return False, access_violation_message(result.returncode, version)
            if output:
                return False, output
            return False, f"Process exited with code {result.returncode}"
    except subprocess.TimeoutExpired:
        return False, "Connection timed out"
    except Exception as e:
        return False, str(e)


# ─── Interactive UI ───────────────────────────────────────────────────────────

def print_banner():
    title = f"DaVinci Resolve MCP Server — Installer v{VERSION}"
    subtitle = "37 compound · 390 full · 3 platforms"
    print()
    print(bold("  ╔══════════════════════════════════════════════════════╗"))
    print(bold(f"  ║{title:^54}║"))
    print(bold("  ╠══════════════════════════════════════════════════════╣"))
    print(bold(f"  ║{subtitle:^54}║"))
    print(bold("  ╚══════════════════════════════════════════════════════╝"))
    print()


def print_step(num, total, text):
    print(f"\n  {cyan(f'[{num}/{total}]')} {bold(text)}")
    print(f"  {'─' * 50}")


def print_update_status(project_dir, *, force=False, dry_run=False):
    """Best-effort installer update notice."""
    result = check_for_updates(VERSION, project_dir, timeout=2.0, force=force, persist=not dry_run)
    status = result.get("status")
    if status == "update_available":
        version_note = dim(
            f"v{result.get('current_version')} -> v{result.get('latest_version')}"
        )
        release_note = dim(f"Latest release: {result.get('release_url')}")
        print(
            f"  MCP Update: {yellow('Available')} "
            f"{version_note}"
        )
        print(f"  {release_note}")
    elif status == "up_to_date":
        print(f"  MCP Update: {green('Up to date')} {dim(f'v{VERSION}')}")
    elif status == "current_ahead":
        print(f"  MCP Update: {green('Local build ahead of latest release')} {dim(f'v{VERSION}')}")
    elif status == "disabled":
        print(f"  MCP Update: {dim('Check disabled')}")
    elif status == "error":
        print(f"  MCP Update: {yellow('Could not check')} {dim(str(result.get('error', '')))}")
    return result


def _run_git(project_dir, args, timeout=45):
    try:
        return subprocess.run(
            ["git", "-C", str(project_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired as exc:
        return exc


def _git_ok(result):
    """Whether a `_run_git` result is a command that ran and succeeded."""
    return getattr(result, "returncode", None) == 0


def _git_failure_message(result, fallback):
    if result is None:
        return "git is not available on PATH"
    if isinstance(result, subprocess.TimeoutExpired):
        return "git command timed out"
    output = (result.stderr or result.stdout or "").strip()
    return output or fallback


def _record_update_history(project_dir, entry):
    """Append `entry` to `<project_dir>/logs/update_history.json` (best-effort)."""
    import json as _json
    log_dir = os.path.join(project_dir, "logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        return
    path = os.path.join(log_dir, "update_history.json")
    history = {"entries": []}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = _json.load(fh)
            if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                history = loaded
        except (OSError, ValueError):
            pass
    history.setdefault("entries", []).append(entry)
    # Trim to most recent 200 entries — keep history bounded.
    if len(history["entries"]) > 200:
        history["entries"] = history["entries"][-200:]
    history["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        _write_text_atomically(path, _json.dumps(history, indent=2))
    except OSError:
        pass


def _read_current_version(project_dir):
    """Best-effort read of VERSION constant from src/server.py."""
    server_path = os.path.join(project_dir, "src", "server.py")
    try:
        with open(server_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VERSION = "):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _record_attempt(project_dir, *, kind, success, reason=None, message=None,
                    from_version=None, to_version=None, from_sha=None, to_sha=None,
                    initiator=None, extra=None):
    """Append a structured row to update_history.json. `extra` is merged in flat."""
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kind": kind,  # "update" | "rollback"
        "success": bool(success),
        "reason": reason,
        "message": message,
        "from_version": from_version,
        "to_version": to_version,
        "from_sha": from_sha,
        "to_sha": to_sha,
        "initiator": initiator,
    }
    if isinstance(extra, dict):
        entry.update(extra)
    _record_update_history(project_dir, entry)


def apply_safe_self_update(project_dir, dry_run=False, *, initiator="cli",
                           strategy="refuse_on_dirty"):
    """Apply a guarded git fast-forward update.

    Moves to the release the update check advertises when its tag is on this
    branch, and otherwise to the branch's upstream.

    `strategy` controls behavior when the working tree is dirty:
    - `"refuse_on_dirty"` (default) — return reason="local_changes" without
      touching anything.
    - `"stash_if_needed"` — stash the changes, apply the update, and put them
      back, whether or not the update went through. If they no longer apply,
      leave them in the stash and return stash_pop_conflict=True with the stash
      name so the user can resolve.

    Every attempt — success or failure — is recorded in
    `<project_dir>/logs/update_history.json` so the dashboard can show what
    happened and rollback can find the prior SHA. A dry run changes nothing and
    is not recorded.
    """
    def record(result, **fields):
        if not dry_run:
            _record_attempt(project_dir, kind="update", success=result["success"],
                            reason=result.get("reason"), message=result.get("message"),
                            from_version=result.get("from_version"), to_version=result.get("to_version"),
                            from_sha=result.get("from_sha"), to_sha=result.get("to_sha"),
                            initiator=initiator, extra=fields)
        return result

    def failure(reason, message):
        return {"success": False, "reason": reason, "message": message}

    inside = _run_git(project_dir, ["rev-parse", "--is-inside-work-tree"])
    if not _git_ok(inside):
        return record(failure("not_git", _git_failure_message(inside, "not a git checkout")))

    status = _run_git(project_dir, ["status", "--porcelain"])
    if not _git_ok(status):
        return record(failure("status_failed", _git_failure_message(status, "could not inspect git status")))

    dirty = bool(status.stdout.strip())
    if dirty and strategy != "stash_if_needed":
        return record(failure("local_changes", "local changes are present; continuing with the current build"))

    if dry_run or not dirty:
        result = _fast_forward(project_dir, dry_run=dry_run)
        return record(result, integrity=result.get("integrity"))

    stash_ref = f"mcp-update-autostash-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:6]}"
    stash = _run_git(project_dir, ["stash", "push", "-u", "-m", stash_ref], timeout=30)
    if not _git_ok(stash) or not _find_stash(project_dir, stash_ref):
        # It may have been interrupted after saving and before reporting.
        restored = _restore_stash(project_dir, stash_ref)
        result = failure("stash_failed", _git_failure_message(stash, "git stash push failed"))
        return record(result if restored else {**result, **_stash_left_behind(stash_ref)})

    result = None
    try:
        result = _fast_forward(project_dir)
    finally:
        restored = _restore_stash(project_dir, stash_ref)
    result.update(stash_ref=stash_ref, stash_pop_conflict=not restored)
    if not restored:
        left = _stash_left_behind(stash_ref)
        result["remediation"] = left["remediation"]
        if result["success"]:
            # The update applied; only the changes did not go back on. Don't
            # fail the overall update, but surface the conflict prominently.
            result["reason"] = left["reason"]
    return record(result, stash_ref=stash_ref, stash_pop_conflict=not restored,
                  integrity=result.get("integrity"))


def _stash_left_behind(stash_ref):
    return {
        "reason": "stash_pop_conflict",
        "remediation": (
            f"Your changes are safe in the git stash named {stash_ref}, but did not go back onto this "
            "build. Find it with `git stash list`, then `git stash pop stash@{N}`; "
            "use `git stash drop stash@{N}` if you want to discard them."
        ),
    }


def _find_stash(project_dir, stash_ref):
    """The name of the stash with that message: "" if there is none, None if git cannot say."""
    listing = _run_git(project_dir, ["stash", "list", "--format=%gs"])
    if not _git_ok(listing):
        return None
    return next((f"stash@{{{i}}}" for i, subject in enumerate(listing.stdout.splitlines())
                 if subject.endswith(stash_ref)), "")


def _restore_stash(project_dir, stash_ref):
    """Put back the changes this run stashed. False when they are still stashed.

    Found by name: another stash may have been pushed in the meantime, and a
    plain `git stash pop` would apply that one.
    """
    stash = _find_stash(project_dir, stash_ref)
    if stash == "":
        return True
    return stash is not None and _git_ok(_run_git(project_dir, ["stash", "pop", stash], timeout=60))


def _advertised_release(project_dir, from_version):
    """``(tag ref, sha)`` of the release the update check offers, if it is here.

    (None, None) when the check has no answer, the tag was not fetched, or it is
    not on the branch this checkout follows.
    """
    from src.utils.update_check import check_for_updates as _cfu

    tag = str(_cfu(from_version or "0.0.0", project_dir, force=False).get("latest_tag") or "")
    if not re.fullmatch(r"v?\d[0-9A-Za-z.+-]*", tag):
        return None, None
    ref = f"refs/tags/{tag}"
    commit = _run_git(project_dir, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    if not _git_ok(commit):
        return None, None
    if not _git_ok(_run_git(project_dir, ["merge-base", "--is-ancestor", ref, "@{u}"])):
        return None, None
    return ref, commit.stdout.strip()


def _fast_forward(project_dir, dry_run=False):
    """Fetch and fast-forward a clean checkout. Returns the update's result."""
    upstream = _run_git(project_dir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if not _git_ok(upstream):
        return {"success": False, "reason": "no_upstream",
                "message": _git_failure_message(upstream, "current branch has no configured upstream")}

    # Capture pre-update SHA + version so rollback knows where to revert to.
    from_sha = _head_sha(project_dir)
    from_version = _read_current_version(project_dir)
    start = {"from_version": from_version, "from_sha": from_sha}

    if dry_run:
        return {"success": True, "changed": False, "dry_run": True,
                "message": f"would fast-forward from {upstream.stdout.strip()}"}

    fetch = _run_git(project_dir, ["fetch", "--tags", "--prune"], timeout=90)
    if not _git_ok(fetch):
        return {"success": False, "reason": "fetch_failed", **start,
                "message": _git_failure_message(fetch, "git fetch failed")}

    # What gets installed is the release that was offered, not whatever has
    # been pushed to the branch since it was made.
    integrity = {"verified": None, "expected_sha": None, "actual_sha": None}
    target, expected = None, None
    try:
        target, expected = _advertised_release(project_dir, from_version)
    except Exception as exc:
        integrity["error"] = f"{type(exc).__name__}: {exc}"

    pull = _run_git(project_dir, ["merge", "--ff-only", target or "@{u}"], timeout=120)
    if not _git_ok(pull):
        return {"success": False, "reason": "pull_failed", **start,
                "message": _git_failure_message(pull, "git merge --ff-only failed")}

    to_sha = _head_sha(project_dir)
    integrity["actual_sha"] = to_sha
    if expected:
        # A checkout already past the release keeps its place: the release is
        # in it, which is what there is to confirm.
        integrity["expected_sha"] = expected
        integrity["verified"] = to_sha == expected or _git_ok(
            _run_git(project_dir, ["merge-base", "--is-ancestor", expected, "HEAD"]))

    output = "\n".join(part.strip() for part in (pull.stdout, pull.stderr) if part and part.strip())
    return {
        "success": True, "changed": to_sha != from_sha,
        "message": output or "update complete",
        **start, "to_version": _read_current_version(project_dir), "to_sha": to_sha,
        "stash_ref": None, "stash_pop_conflict": False,
        "integrity": integrity,
    }


def _head_sha(project_dir):
    head = _run_git(project_dir, ["rev-parse", "HEAD"])
    return head.stdout.strip() if _git_ok(head) else None


def _is_commit_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is not None


def _rollback_target(entries, head):
    """The build that was running before the one at `head`, from the history.

    Only updates that moved the checkout count: a run that found nothing new
    started and ended on the same build. Builds somebody already rolled back
    from are passed over, since that is how they were found not to work.
    """
    done = [e for e in reversed(entries) if isinstance(e, dict) and e.get("success")]
    moves = [(e["from_sha"], e.get("to_sha")) for e in done if e.get("kind") == "update"
             and _is_commit_id(e.get("from_sha")) and e["from_sha"] != e.get("to_sha")]
    abandoned = {e.get("from_sha") for e in done if e.get("kind") == "rollback"} - {None}
    seen = {head}

    def build_before(sha):
        return next((before for before, after in moves if after == sha and before not in seen), None)

    if any(after == head for _, after in moves):
        target = build_before(head)
    else:
        # A head the history does not know (a manual pull): go back to where
        # the newest recorded update started.
        target = next((before for before, _ in moves if before != head), None)
    while target in abandoned:
        seen.add(target)
        target = build_before(target)
    return target


def rollback_to_previous_build(project_dir, *, initiator="cli"):
    """git reset --hard to the build that was running before the current one.

    Refuses if local changes or local commits exist, so we never silently lose
    user work. Records a rollback row in update_history.
    """
    import json as _json
    history_path = os.path.join(project_dir, "logs", "update_history.json")
    if not os.path.isfile(history_path):
        return {"success": False, "reason": "no_history", "message": "no update_history.json found"}
    try:
        with open(history_path, "r", encoding="utf-8") as fh:
            history = _json.load(fh)
    except (OSError, ValueError) as exc:
        return {"success": False, "reason": "history_read_failed", "message": str(exc)}
    entries = history.get("entries") if isinstance(history, dict) else None
    entries = entries if isinstance(entries, list) else []

    pre_rollback_sha = _head_sha(project_dir)
    from_sha = _rollback_target(entries, pre_rollback_sha)
    # The ancestor check also covers a commit this repository does not have.
    if from_sha is None or not _git_ok(
            _run_git(project_dir, ["merge-base", "--is-ancestor", from_sha, "HEAD"])):
        return {"success": False, "reason": "no_target",
                "message": "no earlier build to roll back to is recorded for this checkout"}

    status = _run_git(project_dir, ["status", "--porcelain"])
    if not _git_ok(status):
        return {"success": False, "reason": "status_failed", "message": "could not inspect git status"}
    if status.stdout.strip():
        return {"success": False, "reason": "local_changes",
                "message": "local changes are present; commit or stash before rolling back"}
    if not _git_ok(_run_git(project_dir, ["merge-base", "--is-ancestor", "HEAD", "@{u}"])):
        return {"success": False, "reason": "local_commits",
                "message": "this checkout has commits its upstream does not; rolling back would drop them. "
                           f"To go back anyway, keep them on a branch first, then: git reset --hard {from_sha}"}

    pre_rollback_version = _read_current_version(project_dir)

    reset = _run_git(project_dir, ["reset", "--hard", from_sha], timeout=60)
    if not _git_ok(reset):
        msg = _git_failure_message(reset, f"git reset --hard {from_sha} failed")
        _record_attempt(project_dir, kind="rollback", success=False, reason="reset_failed", message=msg,
                        from_version=pre_rollback_version, from_sha=pre_rollback_sha,
                        to_sha=from_sha, initiator=initiator)
        return {"success": False, "reason": "reset_failed", "message": msg}

    to_version = _read_current_version(project_dir)
    _record_attempt(project_dir, kind="rollback", success=True,
                    message=f"rolled back to {from_sha[:10]}",
                    from_version=pre_rollback_version, to_version=to_version,
                    from_sha=pre_rollback_sha, to_sha=from_sha, initiator=initiator)
    return {"success": True, "changed": pre_rollback_sha != from_sha,
            "message": f"rolled back to {from_sha[:10]}",
            "from_version": pre_rollback_version, "to_version": to_version,
            "from_sha": pre_rollback_sha, "to_sha": from_sha}


def preview_update(project_dir):
    """Fetch the target release metadata + scan for breaking-change markers.

    Returns a dict the UI can render before the user confirms the update:
      {success, latest_version, release_notes, breaking_changes, prerelease,
       channel, current_version, target_sha}
    """
    try:
        from src.utils.update_check import check_for_updates  # type: ignore
    except Exception as exc:
        return {"success": False, "error": f"update_check unavailable: {exc}"}
    current = _read_current_version(project_dir) or "0.0.0"
    try:
        result = check_for_updates(current, project_dir, force=True)
    except Exception as exc:
        return {"success": False, "error": str(exc)}
    return {
        "success": True,
        "current_version": current,
        "latest_version": result.get("latest_version"),
        "release_notes": result.get("release_notes") or "",
        "breaking_changes": result.get("release_notes_breaking") or [],
        "prerelease": bool(result.get("prerelease")),
        "channel": result.get("channel"),
        "target_sha": result.get("release_target_sha"),
        "release_url": result.get("release_url"),
        "status": result.get("status"),
    }


def read_update_history(project_dir, limit=20):
    """Most-recent-first list of recorded update attempts. For the dashboard."""
    import json as _json
    path = os.path.join(project_dir, "logs", "update_history.json")
    if not os.path.isfile(path):
        return {"success": True, "entries": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            history = _json.load(fh)
    except (OSError, _json.JSONDecodeError) as exc:
        return {"success": False, "error": str(exc), "entries": []}
    entries = (history.get("entries") or [])[-int(limit):]
    entries.reverse()
    return {"success": True, "entries": entries}


def _restart_installer():
    print(f"  {green('Restarting installer with the updated build...')}")
    os.execv(sys.executable, [sys.executable, *sys.argv])


def _print_update_apply_result(result, *, restart_on_change=True):
    if result.get("success"):
        if result.get("dry_run"):
            print(f"  MCP Update: {yellow('Dry run')} {dim(result.get('message', ''))}")
            return
        print(f"  MCP Update: {green('Update command completed')}")
        message = str(result.get("message") or "").strip()
        if message:
            for line in message.splitlines()[:6]:
                print(f"  {dim(line)}")
        if result.get("changed") and restart_on_change:
            _restart_installer()
        return

    print(f"  MCP Update: {yellow('Not applied')} {dim(result.get('message', ''))}")


def maybe_prompt_for_update(project_dir, result, *, interactive, force_update=False, dry_run=False):
    """Prompt or auto-apply updates only in this human-facing installer."""
    if not result or result.get("status") != "update_available":
        return

    decision = update_prompt_decision(result)
    if force_update or decision.get("action") == "auto":
        print(f"  MCP Update: {yellow('Applying safe fast-forward update...')}")
        _print_update_apply_result(apply_safe_self_update(project_dir, dry_run=dry_run))
        return

    if decision.get("action") == "notify":
        print(f"  {dim('Update policy is notify-only; continuing with the current build.')}")
        return
    if decision.get("reason") == "ignored":
        print(f"  {dim('This release was ignored; continuing with the current build.')}")
        return
    if decision.get("reason") == "snoozed":
        snooze_note = f"Update reminder snoozed until {decision.get('snooze_until_iso')}."
        print(f"  {dim(snooze_note)}")
        return
    if not interactive or dry_run:
        return  # every answer to the prompt below saves something

    latest = result.get("latest_version") or result.get("latest_tag") or "latest"
    print()
    print(f"  {yellow('A newer DaVinci Resolve MCP is available.')} {dim(f'v{VERSION} -> v{latest}')}")
    print(f"  {dim('Safe auto-update only runs for clean git checkouts with a configured upstream.')}")
    print(f"    {cyan('1')}. Update now")
    print(f"    {cyan('2')}. Continue current build")
    print(f"    {cyan('3')}. Remind me tomorrow")
    print(f"    {cyan('4')}. Ignore this version")
    print(f"    {cyan('5')}. Auto-update this checkout when safe")
    print(f"    {cyan('6')}. Never check automatically")
    try:
        choice = input(f"  Select {dim('[2]')} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return

    if choice in ("1", "u", "update", "update now"):
        _print_update_apply_result(apply_safe_self_update(project_dir, dry_run=dry_run))
    elif choice in ("3", "r", "remind", "later", "snooze"):
        snooze_update_prompt(project_dir)
        print(f"  MCP Update: {dim('Reminder snoozed for 24 hours.')}")
    elif choice in ("4", "i", "ignore"):
        ignore_update_version(project_dir, result)
        print(f"  MCP Update: {dim(f'Ignored v{latest}. Newer releases will still prompt.')}")
    elif choice in ("5", "a", "auto", "auto-update", "autoupdate"):
        # The person running the installer is the operator.
        with operator_context():
            set_update_mode(project_dir, "auto")
        print(f"  MCP Update: {green('Safe auto-update enabled for this checkout.')}")
        _print_update_apply_result(apply_safe_self_update(project_dir, dry_run=dry_run))
    elif choice in ("6", "n", "never", "disable", "disabled"):
        set_update_mode(project_dir, "never")
        print(f"  MCP Update: {dim('Automatic update checks disabled for this checkout.')}")


def prompt_yes_no(question, default=True):
    """Prompt for yes/no with a default."""
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"  {question} {dim(suffix)} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


def prompt_clients():
    """Interactive client selection menu."""
    print(f"\n  Which MCP client(s) do you want to configure?\n")

    for i, client in enumerate(MCP_CLIENTS, 1):
        path = client["get_path"]()
        available = path is not None
        status = ""
        if not available:
            status = dim(f" (not available on {platform_name()})")
        elif path and path.exists():
            status = green(" (config exists)")

        num = f"{i:>2}"
        print(f"    {cyan(num)}. {client['name']:<28} {dim(client['notes'])}{status}")

    all_num = str(len(MCP_CLIENTS) + 1).rjust(2)
    manual_num = str(len(MCP_CLIENTS) + 2).rjust(2)
    print(f"\n    {cyan(all_num)}. {bold('All of the above')}")
    print(f"    {cyan(manual_num)}. {bold('Manual setup')} {dim('(print config, I will set it up myself)')}")
    print(f"    {cyan(' 0')}. {dim('Skip client configuration')}")

    print()
    try:
        choice = input(f"  Select (comma-separated, e.g. 1,3,5): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return []

    if not choice or choice == "0":
        return []

    selections = []
    for part in choice.replace(" ", "").split(","):
        try:
            idx = int(part)
            if idx == len(MCP_CLIENTS) + 1:  # "All"
                return CLIENT_IDS + ["manual"]
            elif idx == len(MCP_CLIENTS) + 2:  # "Manual"
                selections.append("manual")
            elif 1 <= idx <= len(MCP_CLIENTS):
                selections.append(MCP_CLIENTS[idx - 1]["id"])
        except ValueError:
            # Try matching by name/id
            part_lower = part.lower()
            for client in MCP_CLIENTS:
                if part_lower in client["id"] or part_lower in client["name"].lower():
                    selections.append(client["id"])
                    break

    return list(dict.fromkeys(selections))  # deduplicate, preserve order

# ─── Main Install Flow ───────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="DaVinci Resolve MCP Server — Universal Installer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              python install.py                            Interactive mode
              python install.py --clients all              Configure all clients
              python install.py --clients cursor,claude-desktop
              python install.py --clients manual           Just print the config
              python install.py --no-venv --clients cursor Skip venv, configure Cursor
              python install.py --dry-run --clients all    Preview without writing
              python install.py --update-policy auto       Enable guarded auto-updates
              python install.py --update-policy never      Disable update checks
        """)
    )
    parser.add_argument(
        "--clients", type=str, default=None,
        help="Comma-separated client IDs, or 'all' / 'manual' (skip interactive prompt)"
    )
    parser.add_argument(
        "--no-venv", action="store_true",
        help="Skip virtual environment creation (use system Python)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Preview config changes without writing files"
    )
    parser.add_argument(
        "--python", type=str, default=None,
        help="Path to Python executable to use in MCP configs"
    )
    parser.add_argument(
        "--server", type=str, default=None,
        help="Path to the MCP server script"
    )
    parser.add_argument(
        "--update-policy",
        choices=["prompt", "auto", "notify", "never"],
        default=None,
        help="Set local update policy: prompt, auto, notify, or never"
    )
    parser.add_argument(
        "--update-now", action="store_true",
        help="Apply a safe git fast-forward update if a newer release is available"
    )
    parser.add_argument(
        "--clear-update-preferences", action="store_true",
        help="Clear ignored-version and snooze update preferences"
    )

    args = parser.parse_args()
    interactive = args.clients is None

    # ── Banner ──
    if interactive:
        print_banner()

    project_dir = Path(__file__).resolve().parent
    total_steps = 5

    if args.dry_run:
        if args.clear_update_preferences or args.update_policy:
            print(f"  MCP Update: {dim('Dry run; update preferences are left as they are')}")
    elif args.clear_update_preferences:
        clear_update_prompt_preferences(project_dir)
        print(f"  MCP Update: {green('Cleared ignored-version and snooze preferences')}")
    if args.update_policy and not args.dry_run:
        with operator_context():
            set_update_mode(project_dir, args.update_policy)
        print(f"  MCP Update: {green('Policy set')} {dim(args.update_policy)}")

    # ══════════════════════════════════════════════════════════════════════
    # STEP 1: Platform & Resolve Detection
    # ══════════════════════════════════════════════════════════════════════

    if interactive:
        print_step(1, total_steps, "Detecting Platform & DaVinci Resolve")

    print(f"  Platform:  {bold(platform_name())} ({platform.machine()})")
    update_result = print_update_status(project_dir, force=args.update_now, dry_run=args.dry_run)
    maybe_prompt_for_update(
        project_dir,
        update_result,
        interactive=interactive,
        force_update=args.update_now,
        dry_run=args.dry_run,
    )

    api_path, lib_path = find_resolve_paths()

    if api_path:
        print(f"  API Path:  {green(api_path)}")
    else:
        print(f"  API Path:  {red('Not found')}")
        if is_linux():
            print(f"  {dim('Tip: DaVinci Resolve typically installs to /opt/resolve/')}")
            print(f"  {dim('     Set RESOLVE_SCRIPT_API environment variable if installed elsewhere')}")

        # Check environment variable fallback
        env_api = os.environ.get("RESOLVE_SCRIPT_API")
        if env_api and os.path.isdir(env_api):
            api_path = env_api
            print(f"  {green('Found via $RESOLVE_SCRIPT_API:')} {api_path}")

    if lib_path:
        print(f"  Library:   {green(lib_path)}")
    else:
        # Not optional, whatever this line used to claim: DaVinciResolveScript
        # is a thin wrapper that loads this binary, so without it every tool
        # fails at import. Saying "API path is sufficient" here sent people
        # looking at their Resolve edition and their preferences instead.
        print(f"  Library:   {red('Not found')} {dim('(required — the scripting API cannot load without it)')}")
        print(f"  {dim('Set RESOLVE_SCRIPT_LIB to the fusionscript library inside your Resolve install,')}")
        print(f"  {dim('or start Resolve and re-run setup so its location can be read from the process.')}")

    resolve_running = check_resolve_running()
    if resolve_running:
        print(f"  Resolve:   {green('Running')}")
    else:
        print(f"  Resolve:   {yellow('Not running')} {dim('(start Resolve to verify connection)')}")

    if not api_path:
        print(f"\n  {yellow('Warning:')} Could not auto-detect DaVinci Resolve installation.")
        print(f"  The installer will continue, but you may need to set RESOLVE_SCRIPT_API manually.")
        if interactive and not prompt_yes_no("Continue anyway?"):
            print(f"\n  {dim('Aborted.')}")
            sys.exit(1)

    # ══════════════════════════════════════════════════════════════════════
    # STEP 2: Python Virtual Environment
    # ══════════════════════════════════════════════════════════════════════

    venv_path = project_dir / "venv"
    venv_python = get_venv_python(venv_path)
    skip_venv = args.no_venv

    if interactive:
        print_step(2, total_steps, "Python Environment")

    if skip_venv:
        print(f"  Skipping venv (--no-venv)")
        python_path = Path(args.python) if args.python else Path(sys.executable)
        require_supported_python(python_path, "Selected Python")
        print(f"  Using:     {python_path}")
    elif venv_path.exists() and venv_python.exists() and not set_aside_unusable_venv(
            venv_path, venv_python, dry_run=args.dry_run):
        print(f"  Venv:      {green('Already exists')} at {dim(str(venv_path))}")
        python_path = venv_python
        require_supported_python(python_path, "Existing venv")

        if supported_mcp_sdk(python_path):
            print(f"  MCP SDK:   {green('Installed')}")
        elif args.dry_run:
            print(f"  MCP SDK:   {yellow('Missing or unsupported')} (would be installed)")
        else:
            print(f"  MCP SDK:   {yellow('Missing or unsupported')} — installing...")
            install_dependencies(venv_path, project_dir)
            print(f"  MCP SDK:   {green('Installed')}")
    elif args.dry_run:
        print(f"  Venv:      {yellow('Would be created')} at {dim(str(venv_path))}")
        python_path = venv_python
    else:
        if interactive:
            create_venv_ok = prompt_yes_no("Create virtual environment?")
        else:
            create_venv_ok = True

        if create_venv_ok:
            require_current_python("Virtual environment")
            create_venv(venv_path)
            python_path = venv_python
            require_supported_python(python_path, "Created venv")
            install_dependencies(venv_path, project_dir)
            print(f"  Venv:      {green('Created')}")
            print(f"  MCP SDK:   {green('Installed')}")
        else:
            python_path = Path(args.python) if args.python else Path(sys.executable)
            require_supported_python(python_path, "Selected Python")
            print(f"  Using system Python: {python_path}")

    # Override python path if explicitly provided
    if args.python:
        python_path = Path(args.python)
        require_supported_python(python_path, "Selected --python")

    # ══════════════════════════════════════════════════════════════════════
    # STEP 3: Locate Server Script
    # ══════════════════════════════════════════════════════════════════════

    if interactive:
        print_step(3, total_steps, "Server Script")

    if args.server:
        server_path = Path(args.server).resolve()
    else:
        # Try to find the compound server first.
        candidates = [
            project_dir / "src" / "server.py",
            project_dir / "src" / "main.py",
        ]
        server_path = None
        for c in candidates:
            if c.exists():
                server_path = c
                break
        if server_path is None:
            server_path = candidates[0]  # default even if not found yet

    if server_path.exists():
        print(f"  Server:    {green(str(server_path))}")
    else:
        print(f"  Server:    {yellow(str(server_path))} {dim('(file not found — check path)')}")

    # The live subtitle preset path imports jszip from this tree. The advanced
    # server entry can fall back to npx; that fallback does not install the
    # packages this checkout's timeline_ai call actually loads (issue #297).
    node_deps = provision_advanced_node_deps(project_dir, dry_run=args.dry_run)
    if node_deps in ("installed", "already installed"):
        print(f"  Node deps: {green(node_deps)}")
    else:
        print(f"  Node deps: {yellow(node_deps)}")
    optional_note = advanced_optional_summary(project_dir)
    if optional_note:
        print(f"  Optional:  {dim(optional_note)}")

    # ══════════════════════════════════════════════════════════════════════
    # STEP 4: Configure MCP Clients
    # ══════════════════════════════════════════════════════════════════════

    if interactive:
        print_step(4, total_steps, "MCP Client Configuration")

    # Determine which clients to configure
    if args.clients:
        if args.clients.lower() == "all":
            selected_ids = CLIENT_IDS
        elif args.clients.lower() == "manual":
            selected_ids = ["manual"]
        else:
            selected_ids = [s.strip() for s in args.clients.split(",")]
    elif interactive:
        selected_ids = prompt_clients()
    else:
        selected_ids = []

    # Show manual config if requested
    show_manual = "manual" in selected_ids
    client_ids = [c for c in selected_ids if c != "manual"]

    configured = []
    problems = []  # what this run was asked for and could not do
    if not server_path.exists():
        problems.append(f"server script not found: {server_path}")

    for client_id in client_ids:
        client = next((c for c in MCP_CLIENTS if c["id"] == client_id), None)
        if not client:
            print(f"  {yellow('Unknown client:')} {client_id}")
            problems.append(f"unknown client: {client_id}")
            continue

        success, message = write_client_config(
            client, python_path, server_path, api_path, lib_path, dry_run=args.dry_run
        )

        if success:
            if args.dry_run:
                print(f"\n  {cyan(client['name'])} {dim('(dry run)')}")
                for line in message.split("\n"):
                    print(f"    {line}")
                configured.append(client["name"])
            else:
                print(f"  {green('✓')} {client['name']:<28} → {dim(message)}")
                configured.append(client["name"])
        else:
            print(f"  {yellow('⊘')} {client['name']:<28}   {dim(message)}")
            # "all" includes clients that do not exist on this platform.
            if client["get_path"]() is not None:
                problems.append(f"{client['name']} was not configured")

    # Show manual config
    if show_manual:
        standard, vscode_fmt, zed_fmt, opencode_fmt, codex_fmt = generate_manual_config(
            python_path, server_path, api_path, lib_path
        )
        env_preview = build_server_env(python_path, api_path, lib_path)
        print(f"\n  {bold('Manual Configuration')}")
        print(f"  {'─' * 50}")
        print(f"\n  {cyan('Standard format')} (Claude Desktop, Cursor, Windsurf, Cline, Roo Code, Continue):")
        print()
        for line in standard.split("\n"):
            print(f"    {line}")
        print(f"\n  {cyan('VS Code format')} (GitHub Copilot agent mode — save as .vscode/mcp.json):")
        print()
        for line in vscode_fmt.split("\n"):
            print(f"    {line}")
        print(f"\n  {cyan('Zed format')} (add to ~/.config/zed/settings.json):")
        print()
        for line in zed_fmt.split("\n"):
            print(f"    {line}")
        print(f"\n  {cyan('OpenCode format')} (add to ~/.config/opencode/opencode.json or a project opencode.json):")
        print()
        for line in opencode_fmt.split("\n"):
            print(f"    {line}")
        print(f"\n  {cyan('Codex CLI format')} (TOML — add to ~/.codex/config.toml):")
        print()
        for line in codex_fmt.split("\n"):
            print(f"    {line}")
        print(f"\n  {cyan('JetBrains IDEs')} (IntelliJ, WebStorm, PyCharm, etc.):")
        print(f"    Settings → Tools → AI Assistant → Model Context Protocol (MCP)")
        print(f"    Add server with command: {python_path} {server_path}")
        for key, value in env_preview.items():
            print(f"    Set env: {key}={value}")
        print()

    if not selected_ids:
        print(f"  {dim('No clients selected — skipping configuration')}")

    # ══════════════════════════════════════════════════════════════════════
    # STEP 5: Verify Connection
    # ══════════════════════════════════════════════════════════════════════

    if interactive:
        print_step(5, total_steps, "Verification")

    verification_failed = False
    if api_path:
        # A dry run may be previewing an environment that is not there yet.
        probe_python = python_path if not args.dry_run or python_path.exists() else Path(sys.executable)
        success, message = verify_resolve_connection(probe_python, api_path, lib_path)
        try:
            py_abi_risk = is_abi_risk_python_version(_version_for_python(probe_python))
        except Exception:
            py_abi_risk = False
        if success:
            if "not running" in message.lower():
                print(f"  API:       {green('Module loads OK')}")
                # If Resolve IS running but the bridge still reported no connection
                # on a 3.13+ interpreter, that is the ABI-mismatch signature.
                if resolve_running and py_abi_risk:
                    print(
                        f"  Resolve:   {yellow('Running, but the scripting bridge returned no connection')}"
                    )
                    print(
                        f"             This can happen on Python 3.13+ with older Resolve builds. "
                        f"If MCP tools fail, recreate the venv with Python 3.10-3.12."
                    )
                elif resolve_running:
                    # Running, healthy interpreter, still no connection. Reporting
                    # "Not running — start Resolve" here (as this branch used to)
                    # is both wrong and a dead end: Resolve *is* running. This is
                    # the free-edition signature — external scripting is gated to
                    # Studio — and the bridge is the way through, so say so
                    # rather than sending the user to restart an app that is up.
                    print(
                        f"  Resolve:   {yellow('Running, but external scripting returned no connection')}"
                    )
                    print(
                        "             On Studio: Preferences > General > "
                        "'External scripting using' = Local."
                    )
                    print(
                        "             On the free edition: external scripting is gated to Studio, "
                        "but the in-app bridge works —"
                    )
                    print(
                        "               python scripts/install_resolve_bridge.py"
                    )
                    print(
                        "               then Workspace > Scripts > resolve_bridge "
                        "(used automatically once running)"
                    )
                else:
                    print(f"  Resolve:   {yellow('Not running')} — start Resolve to use MCP tools")
            else:
                print(f"  Connected: {green(message)}")
        else:
            verification_failed = True
            print(f"  Verify:    {red(message)}")
            if "DLL load failed" in message or "cannot open shared object" in message:
                # This is the shape of a wrong or missing library path, and it
                # is the one failure the installer can diagnose precisely. Say
                # so before offering the interpreter theory below — a reader who
                # is told "try another Python" first will go and do that.
                print(
                    f"             The scripting library named by RESOLVE_SCRIPT_LIB did not load. "
                    f"Current value: {lib_path or dim('(not set)')}"
                )
                print(
                    "             Point RESOLVE_SCRIPT_LIB at the fusionscript library inside your "
                    "Resolve install, or start Resolve and re-run setup."
                )
            if py_abi_risk and "0xC0000005" not in message:
                # The access-violation message already carries this remedy, and
                # states it as a diagnosis rather than a maybe. Do not follow it
                # with a weaker restatement of itself.
                print(
                    f"             On Python 3.13+ this may be an ABI mismatch with Resolve's "
                    f"scripting library — try Python 3.10-3.12 if it persists."
                )
    else:
        verification_failed = True
        print(f"  {yellow('Skipped')} — Resolve API path not detected")

    # ══════════════════════════════════════════════════════════════════════
    # Summary
    # ══════════════════════════════════════════════════════════════════════

    print(f"\n  {'═' * 50}")
    if verification_failed and (configured or show_manual):
        # Writing the configs is not the job; a working connection is. Reporting
        # "Setup complete!" over a failed verification is how an install that
        # never worked gets handed to the user as finished — the error scrolls
        # past mid-output and the last line says success.
        print(f"  {yellow(bold('Setup incomplete — the scripting API did not load.'))}")
        if configured:
            print(f"  Configured: {', '.join(configured)} {dim('(written, but the server will fail to start)')}")
        print()
        print(f"  {bold('Fix the verification error above, then re-run:')}")
        print(f"    {cyan('python install.py')}")
        print()
        print(f"  {dim(f'Server: {server_path}')}")
        print(f"  {dim(f'Python: {python_path}')}")
        if api_path:
            print(f"  {dim(f'API:    {api_path}')}")
        if lib_path:
            print(f"  {dim(f'Library: {lib_path}')}")
        for problem in problems:
            print(f"  {yellow('Also:')} {problem}")
    elif problems:
        print(f"  {yellow(bold('Setup incomplete — not everything could be done.'))}")
        for problem in problems:
            print(f"    - {problem}")
        if configured:
            print(f"  Configured: {', '.join(configured)}")
        print(f"  Fix what is listed above, then re-run {cyan('python install.py')}.")
    elif configured or show_manual:
        print(f"  {green(bold('Setup complete!'))}")
        if configured:
            print(f"  Configured: {', '.join(configured)}")
        print()
        print(f"  {bold('Next steps:')}")
        if not resolve_running:
            print(f"    1. Start DaVinci Resolve")
            print(f"    2. Open your MCP client")
            print(f"    3. Start using natural language to control Resolve!")
        else:
            print(f"    1. Open your MCP client")
            print(f"    2. Start using natural language to control Resolve!")
        print()
        print(f"  {dim(f'Server: {server_path}')}")
        print(f"  {dim(f'Python: {python_path}')}")
        if api_path:
            print(f"  {dim(f'API:    {api_path}')}")
    elif not selected_ids:
        # Same rule as the configured branch above: a failed verification is
        # never "ready". Nothing was written here, so the remedy is the error
        # itself rather than a re-run to fix a config.
        if verification_failed:
            print(f"  {yellow(bold('Environment incomplete — the scripting API did not load.'))}")
            print(f"  {dim('No client configs were written.')}")
            print()
            print(f"  {bold('Fix the verification error above, then re-run:')}")
            print(f"    {cyan('python install.py')}")
        else:
            print(f"  {green(bold('Environment ready!'))}")
            print(f"  Run {cyan('python install.py --clients all')} to configure MCP clients later.")
    else:
        print(f"  {yellow('No clients configured.')}")
        print(f"  Run {cyan('python install.py')} again to retry.")

    print()
    # Exit status has to agree with the summary line above. `npx
    # davinci-resolve-mcp setup` is run from scripts and CI, where a zero over a
    # dead install is the same lie as "Setup complete!" was.
    return 1 if verification_failed or problems else 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        print(f"\n\n  {dim('Interrupted.')}\n")
        sys.exit(1)
