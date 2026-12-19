"""Install the bridge (or just the host-model probe) into Resolve's Scripts folder.

    python scripts/install_resolve_bridge.py --probe-only    # settle the host model first
    python scripts/install_resolve_bridge.py                 # probe + bridge launcher
    python scripts/install_resolve_bridge.py --lua-bridge    # free 21.1+: opt-in Lua mailbox (unsupported)

Deploys to every applicable macOS/Windows/Linux location, including the sandboxed
App Store container used by the free edition — which is why the free edition can
be installed alongside a direct-download Studio without either disturbing the other.

Nothing is started here. Resolve must be restarted after installing so it
re-scans the Scripts folders, and the script is then run from
**Workspace ▸ Scripts**.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = Path.home() / ".config/davinci-resolve-mcp/bridge.json"
ENV_CONFIG_PATH = "DAVINCI_RESOLVE_BRIDGE_CONFIG"
DEFAULT_PORT = 49632


def config_path() -> Path:
    """Bridge config written by this installer and read by the MCP client."""
    override = os.environ.get(ENV_CONFIG_PATH)
    return Path(override).expanduser() if override else DEFAULT_CONFIG_PATH


_SCRIPTS_SUFFIX = "Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"

#: A sandboxed (App Store) build sees its container as HOME, so Resolve's
#: documented per-user path virtualizes to `<container>/Data/` + the SAME suffix.
#: The vendor segment is kept.
#:
#: Two traps, both hit on a real install:
#:
#: 1. `<container>/Data/Library/Application Support/Fusion/Scripts/Utility`
#:    exists and is pre-scaffolded with Color/Comp/Deliver/Edit/Tool/Utility, but
#:    it is **Fusion's standalone tree**, not Resolve's. Keying on "which
#:    directory already exists" picks it over the one the README documents.
#: 2. Resolve does not create its own `Fusion/Scripts` tree until a script is
#:    installed, so requiring the target to pre-exist skips the free edition
#:    entirely — the one build the bridge exists for.
#:
#: So: a container that exists means the edition is installed, and the tree is
#: *created*. Blackmagic's README is the authority on the suffix, not the
#: filesystem.
#:
#: **Correction, measured on free 21.0.3.7:** an earlier version of trap 1 said
#: Resolve "does not scan" the Fusion standalone tree. It does — a marker left in
#: `<container>/Data/Library/Application Support/Fusion/Scripts/Utility` appeared
#: under Workspace ▸ Scripts, as did one in
#: `<container>/Data/Documents/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility`.
#: So Lite scans more locations than the README documents.
#:
#: **Second correction (issue #104), same version, opposite result:** on another
#: free 21.0.3.7 App Store install the documented tree listed *nothing* — not
#: even the Lua canary, which rules out the Python-detection explanation and
#: points at the folder — while the Fusion standalone tree listed all four files
#: with no restart. Two machines, same build, contradictory results.
#:
#: We cannot tell them apart from outside Resolve, so we stop trying to pick a
#: winner and install to BOTH container trees. The documented path stays first
#: (it is the one Blackmagic commits to), the standalone tree is the fallback
#: that demonstrably works where the documented one silently does not. The cost
#: is one extra App Management prompt; the cost of guessing wrong is a bridge
#: that never appears and gives the user nothing to diagnose.
_SANDBOX_MARKER = "com.blackmagic-design."

#: Scanned by Lite in addition to `_SCRIPTS_SUFFIX`, inside the container only.
#: NOT used outside a sandbox: on a normal install this is genuinely Fusion's
#: own tree and has nothing to do with Resolve.
_SANDBOX_FALLBACK_SUFFIX = "Library/Application Support/Fusion/Scripts/Utility"
#: Containers that are not Resolve (RAW Player, RAW Speed Test, Disk Speed Test,
#: the IO XPC helper).
_NON_RESOLVE_CONTAINERS = ("BlackmagicRaw", "DiskSpeedTest", "IOXPC")

#: Windows Scripts/Utility trees, per Blackmagic's own README
#: (docs/reference/resolve_scripting_api.txt, "Specific user"/"All users").
#: Two traps, both live in those two lines:
#:
#: 1. The per-user tree carries a `Support` segment that the all-users tree does
#:    NOT. They are not one layout under two roots, and deriving one from the
#:    other lands in a folder Resolve never scans.
#: 2. The README writes the per-user root as `%APPDATA%\Roaming\...`, which is
#:    wrong — `%APPDATA%` already IS `...\AppData\Roaming`, so following it
#:    literally yields `AppData\Roaming\Roaming\...`. The paths below drop the
#:    doubled segment; both were confirmed present and writable on the Windows 11
#:    machine in issue #106.
_WINDOWS_USER_SCRIPTS_SUFFIX = (
    "Blackmagic Design/DaVinci Resolve/Support/Fusion/Scripts/Utility"
)
_WINDOWS_ALL_USERS_SCRIPTS_SUFFIX = "Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"


#: The product folder both Windows trees hang off. Its existence is the "Resolve
#: is installed" signal — see `_windows_script_candidates`.
_WINDOWS_PRODUCT_ROOT = "Blackmagic Design/DaVinci Resolve"


def _windows_script_candidates() -> list[Path]:
    """Scripts/Utility trees Resolve scans on Windows (issue #106).

    Gated on the *product* folder, not the Scripts/Utility tree, for the same
    reason the sandbox branch is: Resolve does not create its `Fusion/Scripts`
    tree until a script is installed, so requiring the target to pre-exist skips
    a fresh free-edition install — the one build the bridge exists for. The
    product folder is created on first launch, so it answers "is Resolve
    installed" without demanding a folder only we will ever create.

    Per-user first: it is the one a non-elevated account can actually write,
    while `%PROGRAMDATA%` typically needs an elevated prompt. Ordering it first
    means the target that will succeed is also the one reported first.
    """
    candidates: list[Path] = []
    for env_var, suffix in (
        ("APPDATA", _WINDOWS_USER_SCRIPTS_SUFFIX),
        ("PROGRAMDATA", _WINDOWS_ALL_USERS_SCRIPTS_SUFFIX),
    ):
        root = os.environ.get(env_var)
        if not root:
            continue
        target = Path(root) / suffix
        if target.is_dir() or (Path(root) / _WINDOWS_PRODUCT_ROOT).is_dir():
            candidates.append(target)
    return candidates


def _is_resolve_container(path: Path) -> bool:
    if not path.name.startswith(_SANDBOX_MARKER):
        return False
    return not any(marker in path.name for marker in _NON_RESOLVE_CONTAINERS)


def script_targets() -> list[Path]:
    """Every Scripts/Utility folder Resolve will scan on this machine.

    Sandboxed containers are included because the App Store build cannot see the
    normal per-user path — that isolation is exactly what lets the free edition
    coexist with a direct-download Studio install. Each container contributes
    TWO targets (see the module comment on issue #104): the documented tree
    first, then the Fusion standalone tree that Lite also scans.

    Windows has no sandbox and no `~/Library`, so it gets its own candidate list
    (issue #106) — without one this returned empty on every Windows machine and
    the installer exited with "Is Resolve installed?" on a working install.
    Those candidates arrive pre-vetted, like the sandboxed ones: they are gated
    on Resolve's product folder rather than on the Scripts tree, which Resolve
    does not create until a script is installed.
    """
    home = Path.home()
    # Pre-vetted targets, whose tree gets created rather than being required.
    vetted: list[Path] = []
    candidates: list[Path] = []
    if sys.platform == "win32":
        vetted.extend(_windows_script_candidates())
    else:
        candidates = [
            home / _SCRIPTS_SUFFIX,
            Path("/") / _SCRIPTS_SUFFIX,
            home / ".local/share/DaVinciResolve/Fusion/Scripts/Utility",
        ]
        containers = home / "Library/Containers"
        if containers.is_dir():
            for entry in sorted(containers.iterdir()):
                if _is_resolve_container(entry) and (entry / "Data").is_dir():
                    # The container's existence is the signal; the tree gets created.
                    vetted.append(entry / "Data" / _SCRIPTS_SUFFIX)
                    vetted.append(entry / "Data" / _SANDBOX_FALLBACK_SUFFIX)

    usable: list[Path] = []
    for path in candidates:
        # Non-sandboxed: the install created the tree, so require it.
        if path.is_dir() or (path.parent.is_dir() and os.access(path.parent, os.W_OK)):
            usable.append(path)
    usable.extend(vetted)
    return list(dict.fromkeys(usable))


#: Where a Resolve app bundle actually lives. The App Store build installs flat
#: into /Applications; the direct download uses its own folder. RESOLVE_APP
#: overrides both, matching scripts/doctor.py.
_APP_BUNDLE_CANDIDATES = (
    "/Applications/DaVinci Resolve/DaVinci Resolve.app",
    "/Applications/DaVinci Resolve.app",
    "/Applications/DaVinci Resolve Studio.app",
)


def installed_app_bundles() -> list[str]:
    """Resolve app bundles present on this machine."""
    override = os.environ.get("RESOLVE_APP")
    candidates = (override,) + _APP_BUNDLE_CANDIDATES if override else _APP_BUNDLE_CANDIDATES
    return [path for path in candidates if path and Path(path).is_dir()]


def stale_container_warning(targets: list[Path]) -> str | None:
    """Are we about to install into a container left by an *uninstalled* Resolve?

    A container outlives the app that created it — uninstalling Resolve leaves
    the whole `~/Library/Containers/com.blackmagic-design.*` tree behind. Since
    a container's existence is what makes us target it, the installer would
    otherwise report a clean success on a machine with no Resolve at all, and
    the user would go hunting through the Scripts menu of an app they do not
    have (issue #104). Warn rather than refuse: we cannot enumerate every place
    an app bundle might legitimately live, and being wrong in the refusing
    direction blocks a working install.
    """
    if not any("Containers" in str(target) for target in targets):
        return None
    if installed_app_bundles():
        return None
    return (
        "Installed into a sandbox container, but no DaVinci Resolve app bundle "
        "was found on this machine. A container OUTLIVES the app that created "
        "it, so this is what an uninstalled Resolve looks like — the files were "
        "written, but nothing will ever read them. Checked: "
        + ", ".join(_APP_BUNDLE_CANDIDATES)
        + ". If Resolve is installed somewhere else, re-run with RESOLVE_APP "
        "set to its .app bundle to silence this. If it is not installed, "
        "install it first, then re-run."
    )


#: Resolve enumerates `.py` scripts in Workspace > Scripts only when it can find
#: and load a Python 3, and the failure is completely silent: the script sits in
#: the right folder with the right permissions and simply never appears. Lua is
#: embedded, so `.lua` always lists — which is why a Lua canary is installed
#: alongside the probe.
#:
#: **What it actually looks for (issue #143, corrected 2026-08-10).** This check
#: used to require a *framework* build and send everyone else to python.org. That
#: was the right remedy for the wrong reason, and it turned a one-line fix into a
#: system-wide `sudo` install that managed machines often forbid. In
#: `fusionscript.so` — read on Studio 19.1.3.7, a January 2025 binary, matching
#: what the reporter read on 21.0.4.5 — every `Python.framework` reference is
#: Python **2.7**:
#:
#:     /Library/Frameworks/Python.framework/Versions/2.7/
#:     /System/Library/Frameworks/Python.framework/Versions/2.7/
#:
#: There is no `Python.framework/Versions/3` string at all. Python 3 is found by
#: a different mechanism entirely, whose pieces sit adjacent in the binary:
#:
#:     PYTHON3HOME
#:     /usr/local/bin/python3
#:     python3 -c 'import sys; sys.stdout.write("%s.%s|%s" % (sys.version_info.major, sys.version_info.minor, sys.prefix))'
#:     /libpython
#:
#: i.e. resolve `PYTHON3HOME`, else `/usr/local/bin/python3`; probe it for its
#: version and `sys.prefix`; `dlopen` `<prefix>/lib/libpython3.X.dylib`. The
#: ordering is inferred from adjacency rather than decompiled control flow, but
#: the two entry points are not in doubt.
#:
#: That explains every observation the old rule was built on. python.org works
#: because its installer creates `/usr/local/bin/python3` — verified here, where
#: it is a symlink into `Python.framework/Versions/3.11`. Homebrew on Apple
#: silicon installs to `/opt/homebrew/bin`, pyenv to `~/.pyenv/shims`, and uv to
#: `~/.local/share/uv/...`; none of them land `/usr/local/bin/python3`, so none
#: are found. Framework-ness was never the variable — it was correlated with it.
#:
#: So a non-framework interpreter works once Resolve can see it, and `uv`/`pixi`/
#: conda-forge users are not stuck: they can point `PYTHON3HOME` at their prefix
#: without touching a system directory. It must be set with `launchctl setenv`,
#: not `export` — Resolve is GUI-launched and inherits launchd's environment, not
#: any shell's.
_FRAMEWORK_PYTHON_ROOTS = (
    Path("/Library/Frameworks/Python.framework/Versions"),
    Path("/System/Library/Frameworks/Python.framework/Versions"),
)

#: The interpreter path baked into fusionscript.so as the fallback when
#: PYTHON3HOME is unset. This is the one python.org's installer creates.
_FALLBACK_PYTHON3 = Path("/usr/local/bin/python3")

#: Filename of the Lua enumeration canary. Named once: the installer writes it
#: and the post-install guidance counts it, and those two disagreeing is how a
#: user ends up told to expect entries that are not there.
_CANARY_NAME = "resolve_bridge_canary.lua"

_LUA_CANARY = """-- Installed by davinci-resolve-mcp as an enumeration canary.
-- If THIS appears under Workspace > Scripts but resolve_bridge_probe does not,
-- Resolve is listing Lua and silently skipping Python. On Resolve 21.1+ FREE
-- that is expected: Python scripting moved to Studio (issue #203), and nothing
-- below will change it. On Studio, or 21.0.x and earlier, it cannot find a Python 3.
-- It looks at PYTHON3HOME, then /usr/local/bin/python3 -- and nowhere else, which
-- is why Homebrew, pyenv, uv and conda interpreters go unseen. Either point it at
-- the one you have (no sudo, but does NOT survive a reboot):
--   launchctl setenv PYTHON3HOME "$(python3 -c 'import sys; print(sys.prefix)')"
-- (launchctl, not export -- Resolve never sees your shell; and the prefix needs
-- BOTH lib/libpython3.X.dylib and bin/python3 under that unversioned name --
-- Homebrew framework builds often ship only python3.X), or put one where Resolve
-- already looks, which persists:
--   sudo ln -s "$(command -v python3)" /usr/local/bin/python3
-- A python.org build creates that symlink for you. Restart Resolve after.
-- It prints only the advice that fits the build it runs in: a free 21.1 user
-- told to set PYTHON3HOME is chasing a setting that cannot help.
local app = rawget(_G, "resolve")
local version = app and app.GetVersionString and app:GetVersionString() or nil
local product = app and app.GetProductName and app:GetProductName() or ""
local major, minor = tostring(version or ""):match("^(%d+)%.(%d+)")
major, minor = tonumber(major), tonumber(minor)
local free_21_1 = major and (major > 21 or (major == 21 and minor >= 1))
  and not tostring(product):lower():find("studio", 1, true)
local mac = type(jit) == "table" and jit.os == "OSX"
print("Resolve is enumerating scripts. If the Python probe is missing:")
if free_21_1 then
  print("- This is " .. tostring(product) .. " " .. tostring(version) .. ", the FREE edition: Resolve 21.1")
  print("  moved Python scripting to Studio, so .py scripts no longer list at all")
  print("  (issue #203). No Python setting changes that. For an opt-in, unsupported")
  print("  Lua bridge from Workspace > Console: install_resolve_bridge.py --lua-bridge")
elseif version and mac then
  print("- Resolve cannot find a Python 3. Set PYTHON3HOME with launchctl setenv,")
  print("  or install a python.org build. Homebrew/pyenv/uv/conda are not looked at directly.")
elseif version then
  print("- Resolve cannot find a Python 3: install a python.org build (Windows: the")
  print("  registry entry it writes is what Resolve reads).")
else
  print("- Resolve 21.1+ FREE: Python scripting moved to Studio, so .py scripts")
  print("  no longer list at all (issue #203). No Python setting changes that.")
  print("- Studio, or 21.0.x and earlier: Resolve cannot find a Python 3. Set")
  print("  PYTHON3HOME with launchctl setenv, or install a python.org build.")
  print("  Homebrew/pyenv/uv/conda are not looked at directly.")
end
"""


def framework_pythons() -> list[str]:
    """Framework Python versions Resolve can actually see."""
    found: list[str] = []
    for root in _FRAMEWORK_PYTHON_ROOTS:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            # `Versions/Current` is a symlink to a real version — counting it
            # would report two installs where there is one.
            if entry.is_symlink():
                continue
            if (entry / "bin" / "python3").exists() or (entry / "Python").exists():
                found.append(f"{root}/{entry.name}")
    return found


def launchd_env(name: str) -> str | None:
    """A variable's value as a GUI-launched Resolve sees it.

    Deliberately NOT ``os.environ``. Resolve is started from the Dock or Finder,
    so it inherits launchd's environment; a ``export PYTHON3HOME=...`` in the
    terminal running this installer is invisible to it. Reading our own
    environment would report a hit in precisely the case where the user has done
    the wrong thing and needs to be told so.
    """
    import subprocess

    try:
        completed = subprocess.run(
            ["launchctl", "getenv", name],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    value = (completed.stdout or "").strip()
    return value or None


def python3_home_prefix() -> dict:
    """Is PYTHON3HOME set for Resolve, and does it point at a usable Python 3?

    Usable means BOTH halves of what fusionscript.so does with the prefix, whose
    strings sit adjacent in the binary:

        python3 -c 'import sys; ...sys.prefix...'   # run <prefix>/bin/python3
        /libpython                                  # dlopen <prefix>/lib/libpython3.X.dylib

    Checking only the dylib reported `usable: true` for a prefix Resolve cannot
    run, and then Resolve listed zero Python scripts — the exact false all-clear
    this function's docstring already warned about, since "the silent
    non-enumeration symptom is identical and the remedy is not" (issue #182).

    The interpreter must be there under the **unversioned** name. That is the
    literal name in the binary, and it is what makes this trap so easy to hit:
    a Homebrew framework prefix has `bin/python3.13` but no `bin/python3`
    (formula-dependent — python@3.14 ships one, python@3.11 and python@3.13 do
    not), while carrying a perfectly good `lib/libpython3.13.dylib`. Half the
    check passes on exactly the interpreter most likely to be tried.

    `framework_pythons()` has always required `bin/python3`; this is the same
    rule applied to the route that skipped it.
    """
    value = launchd_env("PYTHON3HOME")
    result = {
        "value": value,
        "in_launchd": value is not None,
        "in_this_shell": os.environ.get("PYTHON3HOME") or None,
        "dylib": None,
        "interpreter": None,
        "reason": None,
        "usable": False,
    }
    if not value:
        return result

    prefix = Path(value)
    try:
        dylibs = sorted(prefix.glob("lib/libpython3.*.dylib"))
    except OSError:
        dylibs = []
    interpreter = prefix / "bin" / "python3"
    try:
        # .exists() follows symlinks, so a dangling one reads as absent — which
        # is what it is to a Resolve trying to execute it.
        has_interpreter = interpreter.exists()
    except OSError:
        has_interpreter = False

    if dylibs:
        result["dylib"] = str(dylibs[0])
    if has_interpreter:
        result["interpreter"] = str(interpreter)
    result["usable"] = bool(dylibs) and has_interpreter

    if result["usable"]:
        return result
    if dylibs and not has_interpreter:
        versioned = sorted(
            child.name for child in _safe_iterdir(prefix / "bin")
            if child.name.startswith("python3.")
            and not child.name.endswith("-config")
        )
        result["reason"] = (
            f"{prefix}/lib has a libpython dylib but {interpreter} does not "
            f"exist. Resolve runs the UNVERSIONED name `python3`"
            + (f"; this prefix ships only {', '.join(versioned)}. " if versioned else ". ")
            + "Homebrew framework builds are the common case. Either symlink it "
            f"inside the prefix (ln -s {versioned[0] if versioned else 'python3.X'} "
            f"{prefix}/bin/python3), or point PYTHON3HOME at a prefix that has both."
        )
    elif has_interpreter and not dylibs:
        result["reason"] = (
            f"{interpreter} exists but {prefix}/lib has no libpython3.X.dylib "
            "for Resolve to dlopen. A static or non-shared build cannot be "
            "embedded; point PYTHON3HOME at a prefix built with a shared library."
        )
    else:
        result["reason"] = (
            f"{prefix} has neither bin/python3 nor lib/libpython3.X.dylib. "
            "Check the path — it should be a Python `sys.prefix`, which "
            "`python3 -c 'import sys; print(sys.prefix)'` prints."
        )
    return result


def _safe_iterdir(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def fallback_python3() -> dict:
    """`/usr/local/bin/python3` — the path baked into fusionscript.so.

    Present for a python.org install (its installer creates it) and absent for
    Homebrew, pyenv, uv and conda, which is the whole of the "framework Pythons
    only" folklore.
    """
    result = {"path": str(_FALLBACK_PYTHON3), "exists": False, "resolves_to": None}
    try:
        if not _FALLBACK_PYTHON3.exists():
            return result
        result["exists"] = True
        result["resolves_to"] = str(_FALLBACK_PYTHON3.resolve())
    except OSError:
        pass
    return result


#: The first release whose FREE edition no longer runs Python scripts (#203).
_FREE_PYTHON_SCRIPTING_REMOVED = (21, 1)
#: Uninstall entries Resolve writes on Windows (both registry views).
_WINDOWS_UNINSTALL_KEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
)


def _parse_windows_display_version(value: object) -> tuple[int, ...] | None:
    """Resolve's uninstall DisplayVersion folds patch and build into one field.

    Measured on Windows 11: free 21.1.1.10 registers "21.1.10010" (patch * 10000
    + build) while Resolve.exe's own version resource reads 21.1.1.10.
    """
    parts = str(value or "").strip().split(".")
    try:
        numbers = [int(p) for p in parts if p != ""]
    except ValueError:
        return None
    if len(numbers) == 3 and numbers[2] >= 10000:
        return (numbers[0], numbers[1], numbers[2] // 10000, numbers[2] % 10000)
    return tuple(numbers) or None


def _windows_installed_resolve() -> list[dict]:
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    found = []
    for key_path in _WINDOWS_UNINSTALL_KEYS:
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path)
        except OSError:
            continue
        with root:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(root, name) as entry:
                        display = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                        version = winreg.QueryValueEx(entry, "DisplayVersion")[0]
                except OSError:
                    continue
                # "DaVinci Resolve" or "DaVinci Resolve Studio" — not the panels or the keyboard.
                if display not in ("DaVinci Resolve", "DaVinci Resolve Studio"):
                    continue
                found.append({
                    "product": display,
                    "version": _parse_windows_display_version(version),
                    "edition": "studio" if "studio" in display.lower() else "free",
                    "source": "Windows uninstall registry",
                })
    return found


def _macos_installed_resolve() -> list[dict]:
    import plistlib
    found = []
    for bundle in installed_app_bundles():
        try:
            with open(Path(bundle) / "Contents" / "Info.plist", "rb") as handle:
                info = plistlib.load(handle)
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or Path(bundle).stem)
        raw = str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "")
        try:
            version = tuple(int(p) for p in raw.split(".") if p.isdigit()) or None
        except ValueError:
            version = None
        found.append({
            "product": name,
            "version": version,
            # The bundle name is a hint, not proof: the direct download may be either.
            "edition": "studio" if "studio" in name.lower() else "unknown",
            "source": f"{bundle}/Contents/Info.plist",
        })
    return found


def installed_resolve() -> list[dict]:
    """Resolve installs this machine records, without Resolve running.

    Windows reads the uninstall registry; macOS reads app bundles; Linux has no
    fixed place, so it returns [] and nothing is claimed either way.
    """
    if sys.platform == "win32":
        return _windows_installed_resolve()
    if sys.platform == "darwin":
        return _macos_installed_resolve()
    return []


def free_without_python(installs: list[dict]) -> dict | None:
    """The install that will not list .py scripts at all: free edition, 21.1 or later."""
    for item in installs:
        version = item.get("version")
        if item.get("edition") == "free" and version and tuple(version[:2]) >= _FREE_PYTHON_SCRIPTING_REMOVED:
            return item
    return None


_FREE_21_1_ADVICE = (
    "{product} {version} is the FREE edition, and Resolve 21.1 moved Python scripting "
    "to Studio (issue #203): Workspace > Scripts will not list resolve_bridge_probe or "
    "resolve_bridge at all, and no Python setting changes that. The opt-in, unsupported "
    "Lua mailbox bridge runs from Workspace > Console instead: "
    "python scripts/install_resolve_bridge.py --lua-bridge"
)


def python_preflight() -> dict:
    """Will Resolve list the Python probe we are about to install?

    The trap is **macOS-only**: `/Library/Frameworks/...` and
    `/usr/local/bin/python3` are not how Resolve finds Python on Windows or
    Linux (the registry, or the system interpreter). Running the macOS check
    there always found nothing and emitted the macOS remediation — telling the
    Windows 11 user in issue #106, who had a working python.org 3.12, to go
    install the Python they already had. Report "no known reason it will not
    list" off macOS rather than a false alarm; the Lua canary still ships either
    way, so a genuine enumeration problem remains diagnosable.

    On macOS, Resolve is satisfied by EITHER discovery route (see the note on
    `_FRAMEWORK_PYTHON_ROOTS`), so requiring a framework build failed a `uv` or
    `pixi` user who had a perfectly good interpreter and sent them to a
    system-wide `sudo` install they may not be permitted to run — issue #143,
    where free Resolve 21.0.4.5 ran the bridge on uv-managed CPython 3.12.13
    with no python.org Python on the machine at all.
    """
    blocked = free_without_python(installed_resolve())
    if blocked is not None:
        # Checked first and on every OS: no interpreter detail matters on a build
        # that does not run Python scripts (#203). Before this, Windows and Linux
        # answered True unconditionally and the next steps pointed at a menu
        # entry that cannot exist.
        return {
            "framework_pythons": [],
            "python3_home": None,
            "fallback_python3": None,
            "resolve_will_list_python_scripts": False,
            "detected_install": blocked,
            "advice": _FREE_21_1_ADVICE.format(
                product=blocked["product"], version=".".join(str(p) for p in blocked["version"])),
        }
    if sys.platform != "darwin":
        return {
            "framework_pythons": [],
            "python3_home": None,
            "fallback_python3": None,
            "resolve_will_list_python_scripts": True,
            "advice": None,
        }
    frameworks = framework_pythons()
    home = python3_home_prefix()
    fallback = fallback_python3()
    # Either route is sufficient. PYTHON3HOME wins when both are present: that is
    # the order the binary's strings imply, and it is the one the user chose.
    found = home["usable"] or fallback["exists"] or bool(frameworks)
    advice = None
    if home["in_launchd"] and not home["usable"]:
        # A set-but-broken PYTHON3HOME has to be said out loud even when another
        # route exists. PYTHON3HOME is read FIRST, and whether Resolve falls
        # back after choosing a prefix it cannot use is not established — the
        # ordering here is inferred from string adjacency in fusionscript.so,
        # not from decompiled control flow. Reporting a clean bill of health on
        # the strength of a route Resolve may never reach is the failure this
        # whole check exists to prevent (issue #182).
        advice = (
            "PYTHON3HOME is set for Resolve but does not point at a Python 3 it "
            f"can use.\n{home['reason']}\n"
            + ("Another discovery route is present on this machine, but Resolve "
               "reads PYTHON3HOME first and it is NOT established that it falls "
               "back after picking a prefix it cannot use. Fix the prefix or "
               "unset it (launchctl unsetenv PYTHON3HOME) rather than relying "
               "on the fallback.\n" if found else "")
            + "Restart Resolve after changing it. The Lua canary installed "
            "alongside lists regardless, so 'Python not detected' stays "
            "distinguishable from 'wrong folder'."
        )
    elif not found:
        advice = (
            "Resolve cannot find a Python 3, so it will silently ignore every "
            ".py script in its Scripts folders — they will simply not appear in "
            "Workspace > Scripts, with no error. It looks in exactly two places: "
            "the PYTHON3HOME environment variable, then /usr/local/bin/python3. "
            "Homebrew (/opt/homebrew/bin), pyenv, uv and conda land in neither, "
            "which is why they appear 'unsupported'.\n"
            "Fix it either way:\n"
            "  1. Point Resolve at the interpreter you already have, no sudo:\n"
            "       launchctl setenv PYTHON3HOME \"$(python3 -c 'import sys; "
            "print(sys.prefix)')\"\n"
            "     Use launchctl, NOT export — Resolve is launched from the Dock "
            "and never sees your shell's environment. The prefix must contain "
            "BOTH lib/libpython3.X.dylib and bin/python3 under that exact "
            "unversioned name. Note that launchctl setenv does not survive a "
            "reboot: if scripts stop listing weeks later with no error, this is "
            "why.\n"
            "  2. Or symlink an interpreter where Resolve already looks, which "
            "is a file on disk and does persist (needs sudo):\n"
            "       sudo ln -s \"$(command -v python3)\" /usr/local/bin/python3\n"
            "     Check that /usr/local/bin does not precede your normal Python "
            "on PATH before doing this.\n"
            "  3. Or install a python.org build, which creates "
            "/usr/local/bin/python3 for you.\n"
            "Restart Resolve either way, then re-check. The Lua canary installed "
            "alongside will list regardless, so you can tell 'Python not "
            "detected' apart from 'wrong folder'."
        )
    elif home["in_this_shell"] and not home["in_launchd"]:
        # Found by another route, but the user has clearly tried this one and it
        # will not survive into Resolve. Say so before they conclude it worked.
        advice = (
            "PYTHON3HOME is set in this shell but not in launchd, so Resolve "
            "will not see it — Resolve is GUI-launched and inherits launchd's "
            "environment, not your shell's. Python will still be found via "
            "another route this time. To make PYTHON3HOME the one that counts: "
            "launchctl setenv PYTHON3HOME \"$PYTHON3HOME\", then restart Resolve."
        )
    return {
        "framework_pythons": frameworks,
        "python3_home": home,
        "fallback_python3": fallback,
        "resolve_will_list_python_scripts": found,
        "advice": advice,
    }


def ensure_config(port: int, rotate: bool) -> dict:
    path = config_path()
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    token = existing.get("token")
    if rotate or not isinstance(token, str) or len(token) < 43:
        token = secrets.token_urlsafe(32)
    # ResolveOperations requires roots; without them the bridge refuses to start.
    # Conservative default: the user's home. Widen deliberately, not by accident.
    existing_media = [r for r in (existing.get("allowed_media_roots") or []) if isinstance(r, str)]
    existing_output = [r for r in (existing.get("allowed_output_roots") or []) if isinstance(r, str)]
    config = {
        "host": "127.0.0.1",
        "port": port,
        "token": token,
        "auth_clock_skew_seconds": 60,
        "allowed_media_roots": existing_media or [str(Path.home())],
        "allowed_output_roots": existing_output or [str(Path.home() / "Movies")],
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_private(path, json.dumps(config, indent=2, sort_keys=True))
    return config


def _write_private(path: Path, text: str) -> None:
    """Write a file that holds the token, readable only by this user from the start."""
    # Run as a script, so the repository is not on the import path yet.
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from src.utils.private_state import write_private_file
    write_private_file(str(path), text)


def install(*, probe_only: bool, port: int, rotate: bool) -> dict:
    # Write the config first: the launcher embeds its path, and a launcher
    # pointing at a file that does not exist yet is a confusing first run.
    if not probe_only:
        ensure_config(port, rotate)
    targets = script_targets()
    if not targets:
        raise SystemExit(
            "No writable DaVinci Resolve Scripts/Utility folder found. Is Resolve installed?"
        )
    installed: list[str] = []
    # A target can be real, scanned by Resolve, and still unwritable — the
    # Windows all-users tree under %PROGRAMDATA% needs elevation, and Windows
    # `os.access(W_OK)` reports the read-only flag rather than the ACL, so the
    # filter above cannot screen it out. One un-writable target must not abort an
    # install that already succeeded into the per-user tree, so failures are
    # collected and only a clean sweep is fatal.
    skipped: list[tuple[str, str]] = []
    for target in targets:
        try:
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            _install_to(target, probe_only=probe_only, installed=installed)
        except OSError as exc:
            skipped.append((str(target), str(exc)))
    if not installed:
        raise SystemExit(
            "Found DaVinci Resolve Scripts/Utility folders but could not write to "
            "any of them:\n"
            + "\n".join(f"  {path}: {reason}" for path, reason in skipped)
            + "\nRe-run from an account that can write these folders (on Windows, "
            "the %PROGRAMDATA% tree needs an elevated prompt; the per-user "
            "%APPDATA% tree does not)."
        )
    result = {"installed": installed, "probe_only": probe_only, "python": python_preflight()}
    stale = stale_container_warning(targets)
    result["warnings"] = [stale] if stale else []
    if skipped:
        result["warnings"].append(
            "Skipped "
            + str(len(skipped))
            + " unwritable Scripts/Utility folder(s): "
            + "; ".join(f"{path} ({reason})" for path, reason in skipped)
            + ". This is harmless as long as the bridge appears under "
            "Workspace > Scripts."
        )
    result["skipped"] = [path for path, _ in skipped]
    if not probe_only:
        path = config_path()
        loaded = json.loads(path.read_text(encoding="utf-8"))
        result["config"] = {"path": str(path),
                            **{k: v for k, v in loaded.items() if k != "token"}}
    return result


def _install_to(target: Path, *, probe_only: bool, installed: list[str]) -> None:
    """Place the probes, canary and (unless probe-only) the bridge into `target`.

    Raises OSError if the target turns out to be unwritable; `install()` treats
    that as a skip rather than a failure so one un-writable tree cannot abort an
    install that succeeded elsewhere.
    """
    for probe in ("resolve_bridge_probe.py", "resolve_capability_probe.py"):
        shutil.copy2(REPO / "scripts" / probe, target / probe)
        installed.append(str(target / probe))
    # Lua always enumerates; Python only with a framework install. The canary
    # makes "Python not detected" distinguishable from "wrong folder".
    canary = target / _CANARY_NAME
    canary.write_text(_LUA_CANARY, encoding="utf-8")
    installed.append(str(canary))
    if probe_only:
        return
    runtime = target.parents[1] / ".davinci_mcp_runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    for module in ("resolve_bridge.py", "resolve_bridge_ops.py"):
        shutil.copy2(REPO / "src/utils" / module, runtime / module)
        installed.append(str(runtime / module))
    # A sandboxed (App Store) build cannot read ~/.config at all — inside
    # the container `~` IS the container, so an absolute real-home path is
    # unreachable by construction (measured: "Operation not permitted").
    # The runtime dir is already inside the container, so the config goes
    # beside the modules. Same token, so the out-of-sandbox client still
    # authenticates against the selected config path.
    runtime_config = runtime / "bridge.json"
    path = config_path()
    # Not a copy and a chmod: that does nothing on Windows, where the all-users
    # tree under %PROGRAMDATA% is readable by every account.
    _write_private(runtime_config, path.read_text(encoding="utf-8"))
    installed.append(str(runtime_config))
    # The launcher IS the menu entry. Without it the modules sit in the
    # runtime dir with nothing able to start them.
    launcher_source = (REPO / "scripts/resolve_bridge_launcher.py").read_text(encoding="utf-8")
    launcher = launcher_source.replace(
        "@@RUNTIME_ROOT_B64@@",
        base64.urlsafe_b64encode(str(runtime).encode("utf-8")).decode("ascii"),
    ).replace(
        "@@CONFIG_PATH_B64@@",
        base64.urlsafe_b64encode(str(path).encode("utf-8")).decode("ascii"),
    )
    launcher_path = target / "resolve_bridge.py"
    launcher_path.write_text(launcher, encoding="utf-8")
    installed.append(str(launcher_path))


def _lua_mailbox_module():
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from src.utils import resolve_lua_mailbox
    return resolve_lua_mailbox


def install_lua_bridge(*, rotate: bool) -> dict:
    """Opt in to the UNSUPPORTED Lua mailbox bridge for free Resolve 21.1+.

    Creates the private mailbox (POSIX 0700; on Windows inheritance removed and
    one full-control entry for this user, inherited by what is created inside),
    writes the token twice — `bridge.json` for this client, `config.lua` for the
    Lua loop, both private — copies the runtime with the mailbox path written in,
    and finally the `enabled` marker the loop requires. Nothing is started.
    """
    lua = _lua_mailbox_module()
    folder = lua.mailbox_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    restricted, how = lua.restrict_folder(folder)
    private, why = lua.check_privacy(folder)
    marker = folder / lua.ENABLED_MARKER
    if not private:
        # An earlier enable must not outlive the check that just failed: a
        # running loop stops within a second of its marker going.
        _unlink_quietly(marker)
        raise SystemExit(
            f"Could not make {folder} private to this user ({how}; {why}). The Lua bridge "
            "acts on signed requests that land in that folder, so it is disabled.")
    stopped = False
    if rotate and marker.exists():
        # A loop still holding the old key could no longer be stopped by a
        # signed request; take its marker away and let it see that first.
        _unlink_quietly(marker)
        stopped = _wait_for_loop_to_stop(lua, folder)
    config_file = folder / lua.CONFIG_JSON
    token = None
    if config_file.exists() and not rotate:
        try:
            token = json.loads(config_file.read_text(encoding="utf-8")).get("token")
        except (OSError, ValueError):
            token = None
    if not isinstance(token, str) or len(token) < 43:
        token = secrets.token_urlsafe(32)
    skew = 60
    _write_private(config_file, json.dumps({"auth_clock_skew_seconds": skew, "token": token}, indent=2, sort_keys=True))
    _write_private(folder / lua.CONFIG_LUA, lua.render_config_lua(token, skew))
    _write_private(folder / lua.RUNTIME_FILE, lua.render_runtime(folder))
    _write_private(folder / lua.ENABLED_MARKER,
                   "The Lua mailbox bridge is enabled. Delete this file to disable it;\n"
                   "a running loop stops within a second.\n")
    return {
        "lua_bridge": {
            "mailbox": str(folder),
            "privacy": why,
            "tier": lua.TIER,
            "warning": lua.WARNING,
            "start_line": lua.start_line(folder),
            "operations": list(lua.OPERATIONS),
            "detected_installs": installed_resolve(),
            "stopped_running_loop": stopped,
        }
    }


def _unlink_quietly(path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _wait_for_loop_to_stop(lua, folder, seconds: float = 5.0) -> bool:
    """True once the loop's heartbeat says it stopped (or there is none to read)."""
    import time

    deadline = time.monotonic() + seconds
    while True:
        report = lua.status(folder)
        if not report.get("alive"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def disable_lua_bridge() -> dict:
    lua = _lua_mailbox_module()
    marker = lua.mailbox_dir() / lua.ENABLED_MARKER
    existed = marker.exists()
    _unlink_quietly(marker)
    return {"lua_bridge": {"enabled": False, "was_enabled": existed, "mailbox": str(marker.parent)}}


def lua_next_steps(result: dict) -> list:
    info = result["lua_bridge"]
    restart = (["A loop that was running stopped for the new key; start it again (step 2).", ""]
               if info.get("stopped_running_loop") else
               ["A loop already running keeps the code it started with: stop it and start it",
                "again to pick up a new version.", ""])
    return [
        "Lua mailbox bridge enabled (opt-in, UNSUPPORTED tier):",
        "  " + info["warning"],
        "",
        *restart,
        "Next:",
        "  1. In DaVinci Resolve open Workspace > Console (Lua).",
        "  2. Paste this line and press Enter; the Console stays busy while it runs:",
        "       " + info["start_line"],
        "  3. Check it from here:  python scripts/resolve_lua_bridge.py status",
        "",
        "Stop it with  python scripts/resolve_lua_bridge.py stop  (or disable it with",
        "--disable-lua-bridge, which a running loop notices within a second).",
    ]


def canary_count(result: dict) -> int:
    """How many identical `resolve_bridge_canary` entries Resolve will list.

    One per Scripts/Utility folder installed into, all with the same filename,
    so they are indistinguishable in the menu. Reported in issue #219 by a user
    who reasonably read two identical entries as a broken install.
    """
    return sum(1 for path in result.get("installed", [])
               if str(path).endswith(_CANARY_NAME))


def next_steps(result: dict) -> list:
    """The post-install instructions, as lines.

    Built rather than printed inline so the canary-only branch is testable: it
    is the single most likely outcome on macOS and, until issue #219, the only
    one the installer had no words for. The user followed step 3 to a menu
    entry that cannot exist, and the explanation was sitting in a Lua comment
    they had no reason to open.
    """
    lines = [
        "Next:",
        "  1. Restart DaVinci Resolve so it re-scans the Scripts folders.",
        "  2. Open a saved project (the Scripts menu is empty in Project Manager).",
        "  3. Workspace > Scripts > resolve_bridge_probe  — run it TWICE.",
        # The probe runs INSIDE Resolve, which never sees the shell's
        # DAVINCI_RESOLVE_BRIDGE_CONFIG — it always writes to the fixed default
        # directory, so the guidance must not follow the override.
        "  4. Read ~/.config/davinci-resolve-mcp/host-model-probe.json",
    ]
    detected = (result.get("python") or {}).get("detected_install")
    if detected:
        lines += [
            "",
            f"This machine has {detected['product']} "
            f"{'.'.join(str(p) for p in detected['version'])}: the FREE edition, 21.1 or",
            "later. Step 3 will not find resolve_bridge_probe there (issue #203). The",
            "opt-in, unsupported alternative is the Lua mailbox bridge:",
            "  python scripts/install_resolve_bridge.py --lua-bridge",
        ]
    count = canary_count(result)
    if count > 1:
        lines += [
            "",
            f"Expect {count} identical 'resolve_bridge_canary' entries — one per Scripts",
            "folder this installed into. That is normal, not a double install; running",
            "any one of them is the same as running any other.",
        ]
    lines += [
        "",
        "If step 3 shows no 'resolve_bridge_probe' and you can only see",
        "'resolve_bridge_canary':",
        "  - The install worked. Do not re-run it. That is the canary doing its job:",
        "    Resolve is enumerating scripts, listing Lua, and skipping Python.",
        "  - Run 'resolve_bridge_canary' and read its output in Workspace > Console.",
        "    It reports with print(), not a dialog, so with no Console open it looks",
        "    like nothing happened.",
        "  - What it means depends on your edition:",
        "      * Resolve 21.1+ FREE — Python scripting moved to the Studio edition,",
        "        so .py files no longer list there at all and no Python setting will",
        "        change that. See issue #203.",
        "      * Studio, or 21.0.x and earlier — Resolve cannot find a Python 3. It",
        "        looks at PYTHON3HOME and then /usr/local/bin/python3 and nowhere",
        "        else, which is why Homebrew, pyenv, uv and conda builds go unseen.",
        "        The canary's own output carries the fix.",
    ]
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--probe-only", action="store_true",
                        help="install only the host-model probe (run this first)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--rotate-token", action="store_true")
    parser.add_argument("--lua-bridge", action="store_true",
                        help="opt in to the UNSUPPORTED Lua mailbox bridge for free Resolve 21.1+ "
                             "(started from Workspace > Console); installs nothing into Scripts")
    parser.add_argument("--disable-lua-bridge", action="store_true",
                        help="turn the Lua mailbox bridge off again (keeps its files)")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        raise SystemExit("--port must be 1024..65535")
    if args.lua_bridge and args.disable_lua_bridge:
        raise SystemExit("--lua-bridge and --disable-lua-bridge contradict each other")
    if args.disable_lua_bridge:
        print(json.dumps(disable_lua_bridge(), indent=2, sort_keys=True))
        return 0
    if args.lua_bridge:
        result = install_lua_bridge(rotate=args.rotate_token)
        print(json.dumps(result, indent=2, sort_keys=True))
        print()
        for line in lua_next_steps(result):
            print(line)
        return 0

    result = install(probe_only=args.probe_only, port=args.port, rotate=args.rotate_token)
    print(json.dumps(result, indent=2, sort_keys=True))
    print()
    if not result["python"]["resolve_will_list_python_scripts"]:
        print("!" * 72)
        print("WARNING: " + result["python"]["advice"])
        print("!" * 72)
        print()
    for warning in result["warnings"]:
        print("!" * 72)
        print("WARNING: " + warning)
        print("!" * 72)
        print()
    for line in next_steps(result):
        print(line)
    return 0

if __name__ == "__main__":
    sys.exit(main())
