#!/usr/bin/env python3
"""
Platform-specific functionality for DaVinci Resolve MCP Server
"""

import os
import sys
import platform

from .install_trust import may_load

#: Returned in place of a path that must not be loaded. Nothing can exist below
#: the null device, so nobody can create it, and it stays refused when the
#: server writes it to RESOLVE_SCRIPT_* and those are read back.
REFUSED_PATH = os.path.join(os.path.abspath(os.devnull), "refused-resolve-install")


def get_platform():
    """Identify the current operating system platform.
    
    Returns:
        str: 'windows', 'darwin' (macOS), or 'linux'
    """
    system = platform.system().lower()
    if system == 'darwin':
        return 'darwin'
    elif system == 'windows':
        return 'windows'
    elif system == 'linux':
        return 'linux'
    return system

def _default_resolve_paths(platform_name):
    """(api_path, lib_path) where each platform's installer puts them."""
    if platform_name == 'darwin':  # macOS
        api_path = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
        lib_path = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"

    elif platform_name == 'windows':  # Windows
        program_files = os.environ.get('PROGRAMDATA', 'C:\\ProgramData')
        program_files_64 = os.environ.get('PROGRAMFILES', 'C:\\Program Files')

        api_path = os.path.join(program_files, 'Blackmagic Design', 'DaVinci Resolve', 'Support', 'Developer', 'Scripting')
        lib_path = os.path.join(program_files_64, 'Blackmagic Design', 'DaVinci Resolve', 'fusionscript.dll')

    elif platform_name == 'linux':  # Linux (not fully implemented)
        # Default locations for Linux - these may need to be adjusted
        api_path = "/opt/resolve/Developer/Scripting"
        lib_path = "/opt/resolve/libs/fusionscript.so"

    else:
        # Fallback to macOS paths if unknown platform
        api_path = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
        lib_path = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"

    return api_path, lib_path


def get_resolve_paths():
    """Get platform-specific paths for DaVinci Resolve scripting API.

    A path the operator names in the environment is used as it is. One found
    here is used only when no other ordinary user could have put it there.

    Returns:
        dict: Dictionary containing api_path, lib_path, and modules_path
    """
    platform_name = get_platform()
    api_path, lib_path = _default_resolve_paths(platform_name)

    # An explicit install location wins over the platform default: Resolve is
    # not always under /Applications (external volume, custom install dir).
    env_lib = os.environ.get("RESOLVE_SCRIPT_LIB")
    if env_lib and os.path.isfile(env_lib):
        lib_path = env_lib
    elif not os.path.isfile(lib_path):
        # No usable override and nothing at the default: look for the real
        # install before handing back a path we already know is not there.
        # The default is kept as the return value when discovery finds nothing,
        # so the failure message still names the location people expect.
        lib_path = discover_scripting_lib(platform_name) or lib_path
    elif not may_load(lib_path, "RESOLVE_SCRIPT_LIB"):
        lib_path = discover_scripting_lib(platform_name) or REFUSED_PATH

    # The scripting directory is looked for the same way, after the library,
    # because where the library turned out to be says where this install keeps
    # the rest. The default above is kept when nothing is found, for the same
    # reason as the library's.
    env_api = os.environ.get("RESOLVE_SCRIPT_API")
    if lib_path == REFUSED_PATH:
        # Blackmagic's module loads the default library by itself when the one
        # it is given fails, so the module has to be out of reach too.
        api_path = REFUSED_PATH
    elif env_api and os.path.isdir(env_api):
        api_path = env_api
    else:
        api_path = discover_scripting_api(platform_name, lib_path=lib_path) or (
            api_path if may_import_from(api_path) else REFUSED_PATH)
    modules_path = os.path.join(api_path, "Modules")

    return {
        "api_path": api_path,
        "lib_path": lib_path,
        "modules_path": modules_path
    }


def may_import_from(scripting_dir):
    """May this process import the module in this scripting directory?"""
    return may_load(os.path.join(scripting_dir, SCRIPTING_MODULE), "RESOLVE_SCRIPT_API", open_parents=True)


_DRIVE_FIXED = 3


def _windows_drive_type(drive):
    """GetDriveTypeW's answer, or None off Windows."""
    import ctypes
    windll = getattr(ctypes, "windll", None)
    return windll.kernel32.GetDriveTypeW(drive) if windll else None


def _windows_lib_candidates():
    r"""Plausible `fusionscript.dll` locations on this machine.

    `%PROGRAMFILES%` is not a constant — a 64-bit install can sit under
    `%PROGRAMW6432%` — and Resolve is routinely moved to a second drive
    because the application and its caches are large. Every fixed drive is
    probed, two fixed paths each, no directory walk; A: and B: are skipped so a
    machine with a floppy-mapped letter does not stall. Network shares and
    removable drives are skipped: the library is loaded into this process, and
    anyone can put a folder with this name on a stick or a share. Resolve is
    still found there while it runs, or through RESOLVE_SCRIPT_LIB.

    This is reached from `get_resolve_paths()`, which runs at import time, so
    the real cost is one `ps`/`wmic` spawn at server startup and only when the
    platform default is absent.
    """
    relative = os.path.join("Blackmagic Design", "DaVinci Resolve", "fusionscript.dll")
    candidates = []
    for variable in ("PROGRAMFILES", "PROGRAMW6432", "PROGRAMFILES(X86)"):
        base = os.environ.get(variable)
        if base:
            candidates.append(os.path.join(base, relative))
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = f"{letter}:\\"
        if not os.path.isdir(drive) or _windows_drive_type(drive) not in (None, _DRIVE_FIXED):
            continue
        candidates.append(os.path.join(drive, relative))
        candidates.append(os.path.join(drive, "Program Files", relative))
    return candidates


def _macos_bundles():
    """Installer, App Store Studio, then the free App Store app.

    Imported lazily: this module is loaded while Resolve support is still
    being located, and `resolve_runtime` is the list launch already uses.
    """
    from .resolve_runtime import MACOS_RESOLVE_APPS
    return MACOS_RESOLVE_APPS


def _macos_lib_candidates():
    """Every macOS bundle's fusionscript, in launch order.

    The default above names `/Applications/DaVinci Resolve/DaVinci Resolve.app`.
    The free App Store build installs to `/Applications/DaVinci Resolve.app`,
    and App Store Studio to `/Applications/DaVinci Resolve Studio.app`.
    """
    inside_bundle = os.path.join("Contents", "Libraries", "Fusion", "fusionscript.so")
    return [os.path.join(bundle, inside_bundle) for bundle in _macos_bundles()]


def _macos_api_candidates():
    """In-bundle scripting dirs, for builds that never write /Library.

    Checked only when the system scripting directory is absent. The installer
    build's /Library path stays the default when it exists.
    """
    inside_bundle = os.path.join("Contents", "Resources", "Developer", "Scripting")
    return [os.path.join(bundle, inside_bundle) for bundle in _macos_bundles()]


#: The file that makes a directory the scripting directory.
SCRIPTING_MODULE = os.path.join("Modules", "DaVinciResolveScript.py")

#: From the directory holding the scripting library to where that same install
#: keeps Developer/Scripting. An install moved to another drive or volume takes
#: both along, so this finds the directory wherever the install is.
_API_RELATIVE_TO_LIB = {
    # <bundle>/Contents/Libraries/Fusion/fusionscript.so
    "darwin": ("../../Resources/Developer/Scripting",),
    # <install>\fusionscript.dll
    "windows": ("Developer/Scripting", "Support/Developer/Scripting"),
    # <root>/libs/Fusion/, <root>/libs/ or <root>/bin/
    "linux": ("../../Developer/Scripting", "../Developer/Scripting", "Developer/Scripting"),
}


def _path_module(platform_name):
    """The path rules of the platform being described, not of the one running.

    The candidates are built as text, so they can be listed and tested for any
    platform from any other. On the platform itself this is `os.path`.
    """
    import ntpath
    import posixpath
    return ntpath if platform_name == "windows" else posixpath


def _system_api_candidates(platform_name):
    """Where each platform's installer has put Developer/Scripting, across versions.

    The layout has not been one path per platform. Windows keeps it under
    `Support`; the macOS installer has kept it beside `Support`'s parent, and a
    21.2 install was reported (PR #419, not confirmed here) with it under
    `Support` there too. Both spellings are listed on both systems, so a build
    that moves it one way or the other is found without a new release.
    """
    paths = _path_module(platform_name)
    vendor = paths.join("Blackmagic Design", "DaVinci Resolve")
    spellings = (paths.join("Developer", "Scripting"), paths.join("Support", "Developer", "Scripting"))
    if platform_name == "darwin":
        root = "/Library/Application Support/Blackmagic Design/DaVinci Resolve"
        return [root + "/Developer/Scripting", root + "/Support/Developer/Scripting"]
    if platform_name == "windows":
        candidates = []
        for variable, fallback in (("PROGRAMDATA", "C:\\ProgramData"), ("ALLUSERSPROFILE", None)):
            base = os.environ.get(variable) or fallback
            if base:
                # Support first: it is where every Windows build so far has it.
                candidates.extend(paths.join(base, vendor, spelling) for spelling in reversed(spellings))
        for variable in ("PROGRAMFILES", "PROGRAMW6432"):
            base = os.environ.get(variable)
            if base:
                candidates.append(paths.join(base, vendor, spellings[0]))
        return candidates
    if platform_name == "linux":
        home = os.path.expanduser("~")
        return [
            "/opt/resolve/Developer/Scripting",
            "/opt/resolve/libs/Fusion/Developer/Scripting",
            "/home/resolve/Developer/Scripting",
            paths.join(home, ".local", "share", "DaVinciResolve", "Developer", "Scripting"),
        ]
    return []


def scripting_api_candidates(platform_name=None, lib_path=None):
    """Every place Developer/Scripting may be, most expected first. Checks nothing.

    Order: the installer's system-wide locations, which stay first so a machine
    that has one keeps using it; then the install the scripting library was
    found in, which covers a Resolve that is running from, or was installed to,
    somewhere no list names; then the macOS bundles, for App Store builds that
    never write the system-wide directory.
    """
    if platform_name is None:
        platform_name = get_platform()
    candidates = list(_system_api_candidates(platform_name))
    if lib_path:
        paths = _path_module(platform_name)
        lib_dir = paths.dirname(lib_path)
        for relative in _API_RELATIVE_TO_LIB.get(platform_name, ()):
            candidates.append(paths.normpath(paths.join(lib_dir, *relative.split("/"))))
    if platform_name == "darwin":
        # macOS paths in macOS form, whatever this is running on: the bundle
        # list is joined with the host's separator.
        candidates.extend(candidate.replace(os.sep, "/") if os.sep != "/" else candidate
                          for candidate in _macos_api_candidates())
    ordered = []
    for candidate in candidates:
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def discover_scripting_api(platform_name=None, lib_path=None):
    """The Developer/Scripting directory of the Resolve on this machine, or None.

    A candidate that actually holds `Modules/DaVinciResolveScript.py` wins over
    one that merely exists: an uninstall can leave the directory behind empty,
    and with two Resolves installed only one of the candidates may be whole.
    Failing that, the first candidate that exists at all is returned, which is
    what this lookup did before it checked contents.

    A candidate another ordinary user could have supplied is passed over: its
    module would be imported into this process.
    """
    candidates = scripting_api_candidates(platform_name, lib_path=lib_path)
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, SCRIPTING_MODULE)) and may_import_from(candidate):
            return candidate
    for candidate in candidates:
        if os.path.isdir(candidate) and may_import_from(candidate):
            return candidate
    return None


def _linux_lib_candidates():
    """The documented /opt layouts, both of which Blackmagic has shipped."""
    return [
        "/opt/resolve/libs/Fusion/fusionscript.so",
        "/opt/resolve/libs/fusionscript.so",
        "/opt/resolve/bin/fusionscript.so",
    ]


def discover_scripting_lib(platform_name=None):
    """Locate the scripting library of a Resolve installed outside the default.

    Order: the running Resolve first — its executable path is the install
    location, so it needs no guessing and covers every platform — then the
    conventional roots for that platform, for when Resolve is not up at the
    moment (installer runs, cold starts). A library another ordinary user could
    have supplied is passed over; see `install_trust`.

    Returns None when nothing is found, which leaves the caller's default in
    place rather than substituting a second guess.
    """
    if platform_name is None:
        platform_name = get_platform()

    # Relative import and a narrow except: this repo has had a run of
    # silent-fallback bugs, and a bare `except Exception` here would swallow a
    # real defect inside running_resolve_lib() as "Resolve is not running".
    try:
        from .resolve_runtime import running_resolve_lib
    except ImportError:
        running_resolve_lib = None
    running = running_resolve_lib() if running_resolve_lib else None
    if running and os.path.isfile(running):
        return running

    by_platform = {
        'windows': _windows_lib_candidates,
        'darwin': _macos_lib_candidates,
        'linux': _linux_lib_candidates,
    }
    builder = by_platform.get(platform_name)
    candidates = builder() if builder else []
    for candidate in candidates:
        if os.path.isfile(candidate) and may_load(candidate, "RESOLVE_SCRIPT_LIB"):
            return candidate
    return None

def get_resolve_plugin_paths():
    """Get platform-specific paths for Resolve plugin install dirs.

    Returns:
        dict: {
            'fuses_dir':  Fusion Fuses directory,
            'dctl_dir':   LUT directory (where regular .dctl files live),
            'aces_idt_dir': ACES IDT transforms (separate scan path; restart
                            required after install),
            'aces_odt_dir': ACES ODT transforms (same caveat),
        }
    """
    platform_name = get_platform()
    home = os.path.expanduser("~")

    # NOTE: The Fuse SDK doc (June 2023) lists Fuses under "Support/Fusion/Fuses"
    # on macOS, but the directory Resolve actually scans is the sibling
    # "Fusion/Fuses" (without "Support") — verified live against Resolve Studio
    # 20.3.2.9 by writing test fuses to both paths and observing which loaded.
    # Per-platform conventions also differ from the SDK doc; we follow the
    # canonical Fusion user-data layout where every Fusion user directory
    # (Macros, Templates, Scripts, Modules, Fuses, ...) lives directly under
    # the platform's Fusion user root.
    if platform_name == 'darwin':
        support = os.path.join(home, "Library", "Application Support",
                               "Blackmagic Design", "DaVinci Resolve")
        fuses_dir = os.path.join(support, "Fusion", "Fuses")
        dctl_dir = os.path.join(support, "LUT")
        aces_root = os.path.join(support, "ACES Transforms")
    elif platform_name == 'windows':
        appdata = os.environ.get('APPDATA', os.path.join(home, 'AppData', 'Roaming'))
        fuses_dir = os.path.join(appdata, 'Blackmagic Design', 'DaVinci Resolve',
                                 'Support', 'Fusion', 'Fuses')
        dctl_dir = os.path.join(appdata, 'Blackmagic Design', 'DaVinci Resolve',
                                'Support', 'LUT')
        aces_root = os.path.join(appdata, 'Blackmagic Design', 'DaVinci Resolve',
                                 'Support', 'ACES Transforms')
    elif platform_name == 'linux':
        base = os.path.join(home, '.local', 'share', 'DaVinciResolve')
        fuses_dir = os.path.join(base, 'Fusion', 'Fuses')
        dctl_dir = os.path.join(base, 'LUT')
        aces_root = os.path.join(base, 'ACES Transforms')
    else:
        support = os.path.join(home, "Library", "Application Support",
                               "Blackmagic Design", "DaVinci Resolve")
        fuses_dir = os.path.join(support, "Fusion", "Fuses")
        dctl_dir = os.path.join(support, "LUT")
        aces_root = os.path.join(support, "ACES Transforms")

    # Resolve scans these subdirs of Fusion/Scripts/ at startup and exposes
    # them in Workspace → Scripts → <category>. Categories per Resolve docs.
    if platform_name == 'darwin':
        scripts_root = os.path.join(support, "Fusion", "Scripts")
    elif platform_name == 'windows':
        scripts_root = os.path.join(appdata, 'Blackmagic Design', 'DaVinci Resolve',
                                    'Support', 'Fusion', 'Scripts')
    elif platform_name == 'linux':
        scripts_root = os.path.join(base, 'Fusion', 'Scripts')
    else:
        scripts_root = os.path.join(support, "Fusion", "Scripts")

    return {
        "fuses_dir": fuses_dir,
        "dctl_dir": dctl_dir,
        "aces_idt_dir": os.path.join(aces_root, "IDT"),
        "aces_odt_dir": os.path.join(aces_root, "ODT"),
        "scripts_root": scripts_root,
        # Category subdirs Resolve actually scans (verified live):
        "scripts_categories": ("Edit", "Color", "Deliver", "Comp",
                               "Tool", "Utility", "Views"),
    }


def setup_environment():
    """Set up environment variables for DaVinci Resolve scripting.
    
    Returns:
        bool: True if setup was successful, False otherwise
    """
    try:
        paths = get_resolve_paths()
        
        os.environ["RESOLVE_SCRIPT_API"] = paths["api_path"]
        os.environ["RESOLVE_SCRIPT_LIB"] = paths["lib_path"]
        
        # Add modules path to Python's path if it's not already there
        if paths["modules_path"] not in sys.path:
            sys.path.append(paths["modules_path"])
        
        return True
    
    except Exception as e:
        print(f"Error setting up environment: {str(e)}")
        return False 