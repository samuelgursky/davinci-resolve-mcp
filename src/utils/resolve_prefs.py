"""Backup settings and library type, read from Resolve's own settings files.

These answer while the scripting API does not. A file holds what Resolve last
wrote, which may be older than what its window shows, so every answer carries
the file's age. Formats were measured on the builds in
`resolve_log.FORMAT_SEEN_ON`; a file that looks different is "unknown".

`dblist.conf` also holds the address, user and password of each network
library. None of those is returned, and a row that does not have the expected
shape is only counted.
"""
from __future__ import annotations

import os
import platform
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from src.utils.resolve_log import FORMAT_SEEN_ON, age, normal_version, read_piece, shown_path, unknown
from src.utils.resolve_runtime import CONFIG_DAT_PATHS

_MAX_BYTES = 2 * 1024 * 1024

#: Returned under Resolve's own names. Which checkbox each one is has not been
#: established for all of them (there are two Live Save keys), so they are not
#: renamed into something that claims to know.
SETTING_KEYS = (
    "IsLiveSaveEnabled", "IsProjectLiveSaveEnabled", "IsTimelineBackupsEnabled", "AutoSaveMode",
    "AutoSaveDuration", "NumAutoSaveBackups", "NumHourlyBackups", "NumDailyBackups", "IsStopRenderOnError",
)
_VALUE = re.compile(r"^ <(\w+)>([^<\r\n]{0,64})</\1>\s*$", re.MULTILINE)
_WRITTEN_BY = re.compile(r'DbAppVer="(\d+(?:\.\d+){1,3})"')
_LIBRARY_TYPES = {"DISK": "disk", "QPSQL": "network"}


def _prefs_file(name: str) -> str:
    override = os.environ.get("BMD_RESOLVE_CONFIG_DIR", "").strip()
    if override:
        return os.path.join(override, name)
    places = CONFIG_DAT_PATHS.get(platform.system().lower(), ("",))
    return os.path.join(os.path.dirname(os.path.expanduser(os.path.expandvars(places[0]))), name)


def _read(name: str) -> Tuple[Optional[str], float, str, Optional[Dict[str, Any]]]:
    """(text, modification time, shown path, the answer instead when there is no text)."""
    path = _prefs_file(name)
    source = shown_path(path)
    try:
        data, modified, whole = read_piece(path, _MAX_BYTES)
    except FileNotFoundError:
        return None, 0.0, source, unknown("Resolve has not written this file here.", source)
    except OSError as exc:
        return None, 0.0, source, unknown(
            f"The file could not be read ({exc.strerror or 'not a regular file'}).", source)
    if not whole:
        return None, 0.0, source, unknown("The file is far larger than expected.", source)
    return data.decode("utf-8", "replace"), modified, source, None


def _typed(text: str) -> Any:
    if text in ("true", "false"):
        return text == "true"
    return int(text) if re.fullmatch(r"-?\d{1,9}", text) else None


def settings(now: Optional[float] = None) -> Dict[str, Any]:
    """Save and backup preferences from config.user.xml."""
    now = time.time() if now is None else now
    text, modified, source, failed = _read("config.user.xml")
    if failed:
        return failed
    if "<SM_UserPrefs" not in text or "</SM_UserPrefs>" not in text:
        return unknown("The file is not in the format this reader knows, or is only half written.", source)
    values = {key: _typed(value) for key, value in _VALUE.findall(text) if key in SETTING_KEYS}
    version = _WRITTEN_BY.search(text)
    return {
        "status": "ok",
        "source": source,
        "age_seconds": age(modified, now),
        "written_by_version": normal_version(version.group(1)) if version else None,
        "format_seen_on": list(FORMAT_SEEN_ON),
        "values": {key: values.get(key) for key in SETTING_KEYS},
        "note": "null means the file does not say. These are Resolve's own key names. A change made in "
                "Preferences may not be in the file yet.",
    }


def _library_row(row: str) -> Optional[Dict[str, Any]]:
    """{type, name, entry, current} for one dblist.conf row, or None when its shape is not the known one.

    Disk rows are ``name:folder::::DISK``. Network rows are
    ``<name><host>:<host>:<user>:<password>:<name>:QPSQL``, with a ``*`` after
    the user of the library in use. The repeated name and host prove that the
    fields were split where Resolve joined them; a password with a colon in it
    fails that test, and the row is dropped rather than shown.
    """
    if row.endswith("::::DISK"):
        name, colon, folder = row[:-len("::::DISK")].partition(":")
        if colon and name and folder:
            return {"type": "disk", "name": name, "entry": name, "current": False}
        return None
    fields = row.split(":")
    if len(fields) == 6 and fields[5] == "QPSQL" and fields[4] and fields[0] == fields[4] + fields[1]:
        return {"type": "network", "name": fields[4], "entry": fields[0], "current": fields[2].endswith("*")}
    return None


def library(now: Optional[float] = None) -> Dict[str, Any]:
    """Which kind of project library Resolve last had open."""
    now = time.time() if now is None else now
    text, modified, source, failed = _read("dblist.conf")
    if failed:
        return failed
    lines = [line.strip("\r") for line in text.split("\n") if line.strip()]
    rows = [_library_row(line) for line in lines]
    known = [row for row in rows if row]
    if lines and not known:
        return unknown("The file is not in the format this reader knows.", source)

    # activedb.conf: one `disk:<entry>` and one `network:<entry>` line, the one in use starred.
    active_text, active_modified, _, _ = _read("activedb.conf")
    starred: List[Tuple[str, str]] = []
    for line in (active_text or "").splitlines():
        kind, colon, entry = line.partition(":")
        if colon and kind in ("disk*", "network*"):
            starred.append((kind[:-1], entry.strip()))
    current: Dict[str, Any] = {"type": "unknown", "name": None}
    if len(starred) == 1:
        kind, entry = starred[0]
        match = next((row for row in known if row["type"] == kind and row["entry"] == entry), None)
        current = {"type": kind, "name": match["name"] if match else None}
        modified = max(modified, active_modified)
    elif not starred:
        marked = [row for row in known if row["current"]]
        if len(marked) == 1:
            current = {"type": marked[0]["type"], "name": marked[0]["name"]}
    return {
        "status": "ok",
        "source": source,
        "age_seconds": age(modified, now),
        "format_seen_on": list(FORMAT_SEEN_ON),
        "current": current,
        "configured": {kind: sum(1 for row in known if row["type"] == kind) for kind in _LIBRARY_TYPES.values()},
        "unrecognised_rows": len(rows) - len(known),
    }
