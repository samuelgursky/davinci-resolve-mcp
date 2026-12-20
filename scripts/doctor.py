#!/usr/bin/env python3
"""Read-only diagnostics for a local DaVinci Resolve MCP setup.

Checks the checkout, Python interpreter, Resolve app and scripting-API paths,
MCP client configs, and probes the DaVinciResolveScript bridge without
mutating anything. The Python-environment checks (bitness against the
fusionscript library, a Python too new for the Resolve build, several Pythons
on PATH) live in doctor_python_env.py. Prints OK/WARN/FAIL lines, each problem
with a `Fix:` line (or JSON with --json, where it is a `fix` key), and exits
nonzero only when a FAIL is present.

Run: `python3 scripts/doctor.py`
Network mode: `python3 scripts/doctor.py --resolve-host 127.0.0.1`

Overridable via environment: DAVINCI_MCP_REPO, DAVINCI_MCP_PYTHON,
CODEX_HOME, CLAUDE_DESKTOP_CONFIG, RESOLVE_APP, RESOLVE_SCRIPT_API,
RESOLVE_SCRIPT_MODULES, RESOLVE_SCRIPT_LIB, RESOLVE_SCRIPT_HOST,
RESOLVE_SCRIPT_TIMEOUT.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


def find_repo_root() -> Path:
    env_repo = os.environ.get("DAVINCI_MCP_REPO")
    if env_repo:
        return Path(env_repo).expanduser().resolve()
    current = Path(__file__).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "src" / "server.py").exists():
            return candidate
    return current.parents[1]


REPO = find_repo_root()
PYTHON = Path(os.environ.get("DAVINCI_MCP_PYTHON", REPO / "venv" / "bin" / "python")).expanduser()
if not PYTHON.exists():
    PYTHON = REPO / ".venv" / "bin" / "python"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
SERVER = REPO / "src" / "server.py"
CODEX_HOME = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
CODEX_CONFIG = CODEX_HOME / "config.toml"
#: Where Resolve installs itself, per platform. Mirrors install.py's
#: RESOLVE_PATHS — kept in step by tests/test_doctor_paths.py, because these
#: being macOS-only is exactly the bug that made doctor useless off macOS.
#:
#: doctor used to hardcode the Darwin values. Run standalone on Windows (i.e.
#: without the env vars the npm/install.py flow injects) it then reported four
#: FAILs naming a `.app` bundle and `fusionscript.so` on a machine that had
#: neither — while install.py detected the very same install correctly, which is
#: what made it so confusing to diagnose (issue #106). Linux had the same bug.
_RESOLVE_PATH_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "darwin": {
        "app": (
            "/Applications/DaVinci Resolve/DaVinci Resolve.app",
            "/Applications/DaVinci Resolve Studio.app",
            "/Applications/DaVinci Resolve.app",
        ),
        "api": (
            "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Resources/Developer/Scripting",
            "/Applications/DaVinci Resolve Studio.app/Contents/Resources/Developer/Scripting",
            "/Applications/DaVinci Resolve.app/Contents/Resources/Developer/Scripting",
        ),
        "lib": (
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
            "/Applications/DaVinci Resolve Studio.app/Contents/Libraries/Fusion/fusionscript.so",
            "/Applications/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
        ),
    },
    "win32": {
        "app": (r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe",),
        "api": (
            r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting",
            r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Developer\Scripting",
        ),
        "lib": (r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",),
    },
    "linux": {
        "app": ("/opt/resolve/bin/resolve",),
        "api": (
            "/opt/resolve/Developer/Scripting",
            "/opt/resolve/libs/Fusion/Developer/Scripting",
        ),
        "lib": (
            "/opt/resolve/libs/Fusion/fusionscript.so",
            "/opt/resolve/bin/fusionscript.so",
        ),
    },
}


def _platform_key(platform: str | None = None) -> str:
    """Which candidate set applies. Unknown platforms fall back to Linux."""
    platform = platform if platform is not None else sys.platform
    if platform == "darwin":
        return "darwin"
    if platform == "win32":
        return "win32"
    return "linux"


def _discovered_default(kind: str) -> str | None:
    """Ask the runtime helpers where Resolve actually is.

    The candidate table above is a table of *conventional* locations. Resolve is
    routinely installed somewhere else — a second drive is the common case,
    because the application and its caches are large (issue #158 reported
    `D:\\Programs\\DaVinci Resolve`). install.py already looks past the table
    via these helpers; doctor did not, so it reported FAIL on installs the
    installer had just configured correctly. That disagreement between two tools
    describing one machine is the same failure shape as issue #106.

    Only consulted when no candidate exists, and only for the two kinds the
    helpers can answer. `api` has no discovery helper, so a non-default install
    can still miss there — worth knowing when reading a report.
    """
    if str(REPO) not in sys.path:
        # doctor is run standalone (`python scripts/doctor.py`) as often as it is
        # run through the launcher, and only the latter puts the repo on the path.
        sys.path.insert(0, str(REPO))

    if kind == "lib":
        try:
            from src.utils.platform import discover_scripting_lib
        except Exception:
            return None
        try:
            discovered = discover_scripting_lib()
        except Exception:
            return None
        return str(discovered) if discovered and Path(discovered).exists() else None

    if kind == "app":
        try:
            from src.utils.resolve_runtime import _executable_from_line, resolve_processes
        except Exception:
            return None
        try:
            processes = resolve_processes() or []
        except Exception:
            return None
        for line in processes:
            executable = _executable_from_line(line)
            if executable and Path(executable).exists():
                return str(executable)
    return None


def _resolve_default(kind: str, platform: str | None = None) -> str:
    """First candidate of `kind` that exists, then discovery, else the first
    candidate (so the FAIL line names the canonical location rather than an
    arbitrary miss)."""
    candidates = _RESOLVE_PATH_CANDIDATES[_platform_key(platform)][kind]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    discovered = _discovered_default(kind)
    if discovered:
        return discovered
    return candidates[0]


def _default_claude_config() -> Path:
    """Claude Desktop's config path, MSIX-aware on Windows (issue #93).

    Claude Desktop for Windows ships as an MSIX package whose %APPDATA% writes
    are virtualized into a per-package container, so the documented
    %APPDATA%\\Claude path is a decoy the app never reads. Mirrors
    install.py's windows_claude_desktop_config().
    """
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        try:
            packages = sorted((local / "Packages").glob("Claude_*"))
        except OSError:
            packages = []
        for pkg in packages:
            virtual = pkg / "LocalCache" / "Roaming" / "Claude"
            if virtual.is_dir():
                return virtual / "claude_desktop_config.json"
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
        return appdata / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/Claude/claude_desktop_config.json").expanduser()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return xdg / "Claude" / "claude_desktop_config.json"


CLAUDE_CONFIG = Path(
    os.environ.get("CLAUDE_DESKTOP_CONFIG", _default_claude_config())
).expanduser()
RESOLVE_APP = Path(os.environ.get("RESOLVE_APP", _resolve_default("app")))
RESOLVE_API = Path(os.environ.get("RESOLVE_SCRIPT_API", _resolve_default("api")))
RESOLVE_MODULES = Path(os.environ.get("RESOLVE_SCRIPT_MODULES", RESOLVE_API / "Modules"))
RESOLVE_LIB = Path(os.environ.get("RESOLVE_SCRIPT_LIB", _resolve_default("lib")))


def run(cmd: list[str], timeout: int = 12) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except Exception as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def run_in_repo(cmd: list[str], timeout: int = 12) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=timeout)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except Exception as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def check(results: list[dict[str, str]], status: str, name: str, detail: str) -> None:
    results.append({"status": status, "name": name, "detail": detail})


def _normalize_separators(text: str) -> str:
    r"""Collapse every run of backslashes to a single forward slash.

    A Windows path does not survive a literal substring test against the file it
    was written into: JSON escapes `C:\Users\x` as `C:\\Users\\x`, and TOML
    may keep it single-escaped or write a literal string. doctor compared the
    unescaped path against the raw file text and so reported the entry missing
    on configs it had itself just written (issue #158).

    Collapsing runs — rather than only the doubled form — is what makes both
    spellings compare equal, and normalizing the needle the same way keeps the
    comparison symmetric.
    """
    return re.sub(r"\\+", "/", text)


def file_contains(path: Path, needles: list[str]) -> tuple[bool, str]:
    if not path.exists():
        return False, "missing"
    text = _normalize_separators(path.read_text(errors="replace", encoding="utf-8"))
    missing = [needle for needle in needles if _normalize_separators(needle) not in text]
    if missing:
        return False, "missing: " + ", ".join(missing)
    return True, "contains davinci-resolve MCP entry"


def version_from_server() -> str:
    if not SERVER.exists():
        return "unknown"
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', SERVER.read_text(errors="replace", encoding="utf-8"), re.M)
    return match.group(1) if match else "unknown"


def git_summary() -> str:
    if not (REPO / ".git").exists():
        return "not a git checkout"
    status = run_in_repo(["git", "status", "--short", "--branch"], timeout=8)
    return status["stdout"] or status["stderr"] or "git status produced no output"


def git_head() -> str:
    if not (REPO / ".git").exists():
        return "not a git checkout"
    head = run_in_repo(["git", "describe", "--tags", "--always", "--dirty"], timeout=8)
    return head["stdout"] or head["stderr"] or "git describe produced no output"


def _refused_install() -> str | None:
    """Why the server would not load the install found here, or None.

    What the environment names is the operator's own choice and is not checked.
    """
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    try:
        from src.utils.install_trust import distrust_reason
    except ImportError:
        return None
    reason = None
    if not os.environ.get("RESOLVE_SCRIPT_LIB"):
        reason = distrust_reason(str(RESOLVE_LIB))
    if reason is None and not (os.environ.get("RESOLVE_SCRIPT_API") or os.environ.get("RESOLVE_SCRIPT_MODULES")):
        reason = distrust_reason(str(RESOLVE_MODULES / "DaVinciResolveScript.py"), open_parents=True)
    return reason


def resolve_probe(
    resolve_host: str | None = None,
    resolve_timeout: float | None = None,
) -> dict[str, Any]:
    if not PYTHON.exists():
        return {"import_ok": False, "error": f"{PYTHON} is missing"}
    refused = _refused_install()
    if refused:
        return {"import_ok": False, "error": f"not loaded: {refused}. If you trust this install, "
                                             "name it in RESOLVE_SCRIPT_LIB and RESOLVE_SCRIPT_API"}

    # Disposable probe: ask the persistent bridge before importing Blackmagic's
    # native Fusion module. fusionscript can leave a RemoteApp thread alive and
    # crash CPython during interpreter finalization. If native import is needed,
    # flush the result and hard-exit so those unsafe finalizers never run.
    code = f"""
import json
import os
import sys
sys.path.insert(0, {str(REPO)!r})
sys.path.insert(0, {str(RESOLVE_MODULES)!r})
native_import_attempted = False
try:
    from src.utils.resolve_connection import connect_resolve
except Exception as exc:
    payload = {{"import_ok": False, "error": repr(exc)}}
else:
    try:
        resolve = connect_resolve(None)
    except Exception as exc:
        payload = {{
            "import_ok": None,
            "import_skipped": True,
            "resolve_connected": False,
            "connection_error": repr(exc),
        }}
    else:
        if resolve is not None:
            payload = {{
                "import_ok": None,
                "import_skipped": True,
                "module": None,
                "resolve_connected": True,
                "transport": "bridge",
                "product": resolve.GetProductName(),
                "version": resolve.GetVersionString(),
            }}
        else:
            native_import_attempted = True
            try:
                import DaVinciResolveScript as dvr
            except Exception as exc:
                payload = {{"import_ok": False, "error": repr(exc)}}
            else:
                try:
                    resolve = connect_resolve(dvr)
                except Exception as exc:
                    payload = {{
                        "import_ok": True,
                        "module": getattr(dvr, "__file__", None),
                        "resolve_connected": False,
                        "connection_error": repr(exc),
                    }}
                else:
                    payload = {{
                        "import_ok": True,
                        "module": getattr(dvr, "__file__", None),
                        "resolve_connected": bool(resolve),
                        "product": resolve.GetProductName() if resolve else None,
                        "version": resolve.GetVersionString() if resolve else None,
                    }}
print(json.dumps(payload), flush=True)
if native_import_attempted:
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
"""
    env = {
        **os.environ,
        "RESOLVE_SCRIPT_API": str(RESOLVE_API),
        "RESOLVE_SCRIPT_LIB": str(RESOLVE_LIB),
        "PYTHONPATH": str(RESOLVE_MODULES),
    }
    if resolve_host is not None:
        env["RESOLVE_SCRIPT_HOST"] = resolve_host
    if resolve_timeout is not None:
        env["RESOLVE_SCRIPT_TIMEOUT"] = str(resolve_timeout)
    process_timeout = 12.0
    configured_timeout = env.get("RESOLVE_SCRIPT_TIMEOUT")
    if configured_timeout:
        try:
            network_timeout = float(configured_timeout)
            if math.isfinite(network_timeout) and network_timeout > 0:
                process_timeout = max(process_timeout, network_timeout + 2)
        except ValueError:
            pass
    proc = subprocess.run(
        [str(PYTHON), "-c", code],
        capture_output=True,
        text=True,
        timeout=process_timeout,
        env=env,
    )
    output = (proc.stdout or proc.stderr).strip()
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        payload = {"import_ok": False, "error": output or f"probe exited {proc.returncode}"}
    payload["returncode"] = proc.returncode
    return payload


def detect_edition(probe: dict[str, Any]) -> str | None:
    """"Studio" / "Free" from the connected product name, or None if unknown.

    Only knowable when something answered. Guessing from an install path would
    be wrong on any machine running both, which is common — the sandboxed free
    edition and a direct-download Studio coexist happily.
    """
    product = str(probe.get("product") or "")
    if not product:
        return None
    return "Studio" if "studio" in product.lower() else "Free"


def bridge_checks(probe: dict[str, Any]) -> list[dict[str, str]]:
    """Report the free-edition in-app bridge as a first-class path.

    The bridge shipped in v2.68.0 and nothing in the diagnostics mentioned it,
    so a free-edition user running doctor saw a wall of failures and no way
    through — which is precisely the conclusion the docs used to push them to.
    """
    results: list[dict[str, str]] = []
    installer = REPO / "scripts" / "install_resolve_bridge.py"
    enabled = os.environ.get("DAVINCI_RESOLVE_BRIDGE", "").strip().lower() not in ("", "0", "false", "no", "off")

    installed_at: list[str] = []
    try:
        sys.path.insert(0, str(REPO / "scripts"))
        import install_resolve_bridge as _bridge  # type: ignore

        for folder in _bridge.script_targets():
            if (folder / "resolve_bridge.py").exists():
                installed_at.append(str(folder))
    except Exception:
        # Never let a diagnostic tool be the thing that crashes.
        installed_at = []

    if installed_at:
        check(results, "OK", "Free-edition bridge", f"installed: {installed_at[0]}")
    elif installer.exists():
        check(
            results, "INFO", "Free-edition bridge",
            "not installed. Only needed on the FREE edition (Studio uses external "
            f"scripting directly). Install: {PYTHON} {installer}",
        )
    else:
        check(results, "WARN", "Free-edition bridge", f"installer missing: {installer}")

    edition = detect_edition(probe)
    if edition:
        check(results, "OK", "Resolve edition", edition)
    elif installed_at or enabled:
        check(results, "INFO", "Resolve edition",
              "unknown — nothing answered, so the edition cannot be read")

    if enabled:
        connected = bool(probe.get("resolve_connected"))
        check(
            results, "OK" if connected else "WARN", "DAVINCI_RESOLVE_BRIDGE",
            "set — the bridge is the only transport tried"
            + ("" if connected else ". Nothing answered: in Resolve run "
               "Workspace > Scripts > resolve_bridge (a saved project must be open)."),
        )
    elif installed_at:
        check(
            results, "INFO", "DAVINCI_RESOLVE_BRIDGE",
            "not set — the bridge is still used automatically if external scripting "
            "is unavailable and the in-Resolve script is running. Set it to 1 to make "
            "the bridge the only transport tried, so its faults surface directly "
            "instead of falling back.",
        )
    results.extend(lua_bridge_checks())
    return results


def lua_bridge_checks() -> list[dict[str, str]]:
    """Report the opt-in Lua mailbox tier for free Resolve 21.1+ (#203).

    Silent unless the user opted in: it is an unsupported tier, and doctor must
    not advertise it as a fix to anyone who has not chosen it. Read-only: it
    reads the heartbeat once and removes nothing (the client cleans up).
    """
    results: list[dict[str, str]] = []
    try:
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from src.utils import resolve_lua_mailbox as _lua  # type: ignore

        report = _lua.status(read_only=True)
    except Exception as exc:
        # Never let a diagnostic tool be the thing that crashes.
        check(results, "WARN", "Lua bridge (free 21.1)", f"status unreadable: {exc}")
        return results
    if not report.get("installed"):
        return results
    privacy = report.get("privacy") or {}
    if not privacy.get("private"):
        check(results, "FAIL", "Lua bridge mailbox", f"not private: {privacy.get('detail')}")
    tier = f"tier {report.get('tier')}. {report.get('warning', '')}"
    if report.get("alive"):
        check(results, "OK", "Lua bridge (free 21.1)",
              f"running on {report.get('product')} {report.get('version')}, heartbeat "
              f"{report.get('heartbeat_age_s')} s old. {tier}")
        for note in report.get("notes") or []:
            check(results, "INFO", "Lua bridge (free 21.1)", str(note))
    else:
        check(results, "WARN" if report.get("enabled") else "INFO", "Lua bridge (free 21.1)",
              f"{report.get('remediation') or 'not running'} ({tier})")
    return results


#: Optional extras and what each unlocks. Absent is INFO, never FAIL — the core
#: install is deliberately small and every feature below refuses honestly with
#: its own install line rather than degrading into a guess.
OPTIONAL_EXTRAS = (
    ("numpy", "colour pre-balance, reference-still matching, sound-density audit", "pip install numpy"),
    ("librosa", "beat / bar / phrase detection for music-driven cutting", "pip install librosa"),
    ("whisper", "transcription, and the word-level tools built on it", "pip install -U openai-whisper"),
    ("open_clip", "visual similarity and find_similar", "pip install open_clip_torch"),
    ("transformers", "CLAP audio embeddings", "pip install transformers"),
    ("cv2", "additional frame analysis", "pip install opencv-python"),
)


def extras_checks() -> list[dict[str, str]]:
    """Report which optional extras are installed and what each would unlock.

    Absence is informational. The point is that a user should not have to
    discover an extra by hitting a refusal mid-workflow — "setup too hard" was
    one of the loudest complaints this release set out to answer, and shipping
    features behind an undocumented `pip install` is the same failure.
    """
    import importlib.util

    results: list[dict[str, str]] = []
    missing: list[str] = []
    for module, unlocks, install in OPTIONAL_EXTRAS:
        try:
            present = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            present = False
        if present:
            check(results, "OK", f"Extra: {module}", unlocks)
        else:
            missing.append(module)
            check(results, "INFO", f"Extra: {module}", f"not installed — {unlocks} ({install})")
    if missing:
        check(
            results, "INFO", "Optional extras",
            f"{len(missing)} of {len(OPTIONAL_EXTRAS)} absent. None are required; each "
            "feature refuses with its install line rather than guessing.",
        )
    return results


def python_env_checks(probe: dict[str, Any]) -> list[dict[str, str]]:
    """Bitness, version-for-this-Resolve, and which-Python checks (C56).

    Kept in their own module because they are the ones worth testing against
    fakes: every input is a probe result or a file header, never the machine.
    """
    try:
        sys.path.insert(0, str(REPO / "scripts"))
        import doctor_python_env  # type: ignore
    except Exception as exc:
        return [{"status": "WARN", "name": "Python environment", "detail": f"checks unavailable: {exc!r}"}]
    try:
        return doctor_python_env.collect(
            server_python=PYTHON,
            lib_path=RESOLVE_LIB,
            app_path=RESOLVE_APP,
            repo=REPO,
            probe=probe,
            claude_config=CLAUDE_CONFIG,
            codex_config=CODEX_CONFIG,
        )
    except Exception as exc:
        # Never let a diagnostic tool be the thing that crashes.
        return [{"status": "WARN", "name": "Python environment", "detail": f"checks failed: {exc!r}"}]


def server_checks() -> list[dict[str, str]]:
    """Every running server and control panel of this user, with its version."""
    results: list[dict[str, str]] = []
    try:
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from src.utils import running_servers  # type: ignore

        found = running_servers.report()
    except Exception as exc:
        # Never let a diagnostic tool be the thing that crashes.
        check(results, "WARN", "Running servers", f"could not be listed: {exc!r}")
        return results
    for row in found["servers"]:
        version = row.get("version") or "a version from before this list, " + (
            f"{row['version_on_disk']} on disk now" if row.get("version_on_disk") else "number unknown")
        check(results, "OK", "Running server",
              f"{row['kind']} {version} (pid {row['pid']}, {row.get('location') or 'location unknown'})")
    if not found["servers"]:
        check(results, "INFO", "Running servers", "none")
    for warning in found["warnings"]:
        check(results, "WARN", "Running servers", warning)
    return results


def change_checks() -> list[dict[str, str]]:
    """Edits a server started and never finished, and Resolve's crashes during edits."""
    results: list[dict[str, str]] = []
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    try:
        from src.utils import change_journal, crash_notes

        changes, crashes = change_journal.status(), crash_notes.status()
    except Exception as exc:
        return [{"status": "WARN", "name": "Unfinished changes", "detail": f"not checked: {exc!r}"}]
    if changes["unfinished"]:
        detail = "; ".join(f"{c['operation']} started {c['started_at']}" for c in changes["unfinished"])
        check(results, "WARN", "Unfinished changes", f"{detail}. {changes['note']}")
    else:
        check(results, "OK", "Unfinished changes", "none on record")
    refused = crashes["refused_calls"]
    if refused:
        check(results, "WARN", "Calls that crash Resolve", "; ".join(
            f"{c['operation']} is refused on {c['resolve_build']} after {c['crashes']} crashes" for c in refused))
    elif crashes["reports_read"]:
        check(results, "OK", "Calls that crash Resolve", f"none refused; {crashes['crash_count']} crash(es) on record")
    else:
        check(results, "INFO", "Calls that crash Resolve", "crash reports are read on macOS only")
    return results


def collect(
    resolve_host: str | None = None,
    resolve_timeout: float | None = None,
) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []

    check(results, "OK" if REPO.exists() else "FAIL", "MCP checkout", str(REPO))
    check(results, "OK" if SERVER.exists() else "FAIL", "Server entrypoint", str(SERVER))
    check(results, "OK" if PYTHON.exists() else "FAIL", "Python", str(PYTHON))
    check(results, "OK" if RESOLVE_APP.exists() else "FAIL", "Resolve app", str(RESOLVE_APP))
    check(results, "OK" if RESOLVE_API.exists() else "FAIL", "Resolve scripting API", str(RESOLVE_API))
    check(results, "OK" if RESOLVE_MODULES.exists() else "FAIL", "Resolve scripting modules", str(RESOLVE_MODULES))
    check(results, "OK" if RESOLVE_LIB.exists() else "FAIL", "Resolve scripting library", str(RESOLVE_LIB))

    needles = [str(SERVER)]
    ok, detail = file_contains(CODEX_CONFIG, needles)
    check(results, "OK" if ok else "WARN", "Codex MCP config", f"{CODEX_CONFIG}: {detail}")
    ok, detail = file_contains(CLAUDE_CONFIG, needles)
    check(results, "OK" if ok else "WARN", "Claude Desktop MCP config", f"{CLAUDE_CONFIG}: {detail}")

    pyver = run([str(PYTHON), "--version"]) if PYTHON.exists() else {"ok": False, "stdout": "", "stderr": "missing"}
    check(results, "OK" if pyver["ok"] else "FAIL", "Python version", pyver["stdout"] or pyver["stderr"])

    probe = resolve_probe(resolve_host, resolve_timeout)
    if probe.get("import_skipped"):
        check(
            results,
            "OK" if probe.get("resolve_connected") else "INFO",
            "DaVinciResolveScript import",
            "skipped — persistent bridge answered; native Fusion module not loaded"
            if probe.get("resolve_connected")
            else "skipped — bridge mode failed before native Fusion import",
        )
    elif probe.get("import_ok"):
        check(results, "OK", "DaVinciResolveScript import", str(probe.get("module")))
    else:
        check(results, "FAIL", "DaVinciResolveScript import", str(probe.get("error")))

    if probe.get("resolve_connected"):
        detail = f"{probe.get('product')} {probe.get('version')}"
        check(results, "OK", "Resolve scripting connection", detail)
    elif probe.get("connection_error"):
        check(
            results,
            "FAIL",
            "Resolve scripting connection",
            str(probe["connection_error"]),
        )
    elif probe.get("import_ok"):
        # This is also exactly what the free edition looks like: the module
        # imports fine and scriptapp refuses, because Blackmagic gates
        # *external* scripting to Studio. Sending someone to toggle a
        # preference that cannot help them is a dead end, so name the bridge
        # here too.
        check(
            results,
            "WARN",
            "Resolve scripting connection",
            "Module import worked, but scriptapp returned no object. On Studio: "
            "External scripting = Local, or Network with --resolve-host set to "
            "the Resolve host IP, then restart Resolve. On the FREE edition "
            "external scripting is gated off entirely — use the in-app bridge "
            "(see 'Free-edition bridge' below).",
        )

    results.extend(python_env_checks(probe))

    results.extend(bridge_checks(probe))

    results.extend(extras_checks())

    results.extend(server_checks())
    results.extend(change_checks())

    check(results, "OK", "MCP server version", version_from_server())
    check(results, "OK", "MCP git head", git_head())
    check(results, "OK", "Git status", git_summary())
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument(
        "--resolve-host",
        help="Resolve host IP for Network scripting mode",
    )
    parser.add_argument(
        "--resolve-timeout",
        type=float,
        help="Network connection timeout in seconds (default: 5)",
    )
    args = parser.parse_args()

    results = collect(args.resolve_host, args.resolve_timeout)
    if args.json:
        print(json.dumps({"checks": results}, indent=2))
    else:
        for item in results:
            print(f"[{item['status']}] {item['name']}: {item['detail']}")
            if item.get("fix"):
                print(f"       Fix: {item['fix']}")

    return 1 if any(item["status"] == "FAIL" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
