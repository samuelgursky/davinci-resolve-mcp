"""What a clip's own settings were before its media was replaced, and what they are after.

ReplaceClip answers True and points the clip at the new file. On Studio 19.1.3 it has also been
seen to blank the clip's input transform (IDT), and nothing in Resolve's answer says so. `snapshot`
reads the clip before and after the call and `compare` reports the difference:

    settings a person makes (input colour, LUT, scaling, flags, marks, ...)   changed -> a warning
    settings a person may make, but a file also carries (Start TC, PAR, ...)  changed -> a warning that says so
    facts about the file (path, codec, size, dates, ...)                      listed, no warning
    everything else Resolve lists for the clip                                listed, no warning
    a setting that could not be read before or after                          a warning that says so

This only reads and never puts a setting back. It covers clip properties only: the source range and
field position of timeline items that use the clip are not compared.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .verified_write import _plain

#: Made by a person in Clip Attributes, the Media Pool or the Color page. A file does not bring these.
PERSON_SETTINGS = (
    "IDT", "Input Color Space", "Input Gamma", "Input LUT", "Input Sizing Preset",
    "Data Level", "Super Scale", "SuperScale Sharpness", "SuperScale Noise Reduction",
    "Sharpness", "Noise Reduction", "Enable Deinterlacing", "H-FLIP", "V-FLIP",
    "Clip Color", "Flags", "In", "Out",
    "Proxy Media Path", "Synced Audio", "Audio Offset", "Offline Reference",
)

#: Editable by a person, and also read from the file. Resolve does not say which of the two it shows.
FILE_OR_PERSON_SETTINGS = (
    "Start TC", "Drop frame", "PAR", "Field Dominance", "Alpha mode", "Clip Name", "Reel Name",
    "Description", "Comments", "Keyword", "Keywords", "People", "Good Take",
    "Shot", "Scene", "Take", "Angle",
)

SETTINGS = PERSON_SETTINGS + FILE_OR_PERSON_SETTINGS

#: Facts that belong to the new file, so a replace is expected to change them.
FILE_FACTS = frozenset({
    "File Path", "File Name", "Clip Directory", "Format", "Type", "Codec", "Video Codec", "Audio Codec",
    "Resolution", "FPS", "Shot Frame Rate", "Frames", "Duration", "Start", "End", "End TC",
    "Bit Depth", "Bit Rate", "Codec Bitrate", "Compression Ratio", "Audio Bit Depth", "Audio Ch", "Sample Rate",
    "Date Added", "Date Created", "Date Modified", "Online Status", "Cloud Sync",
})


def snapshot(clip: Any) -> Dict[str, Any]:
    """Every property Resolve lists for the clip, plus each setting the list leaves out.

    `values` holds only what was answered; None is no answer. `listed` is None when the list
    itself could not be read.
    """
    try:
        listed = clip.GetClipProperty("")
    except Exception:
        listed = None
    if not isinstance(listed, dict) or not listed:
        listed = None
    values = {name: value for name, value in (listed or {}).items() if value is not None and _plain(value)}
    failed = {name for name, value in (listed or {}).items() if not _plain(value)}
    for name in (*SETTINGS, "File Name", "End TC"):  # the last two are what `_follows_file` compares with
        if listed is not None and name in listed:
            continue
        try:
            value = clip.GetClipProperty(name)
        except Exception:
            failed.add(name)
            continue
        if value is not None and _plain(value):
            values[name] = value
        elif value is not None:
            failed.add(name)
    return {"values": values, "listed": None if listed is None else set(listed), "failed": failed}


def compare(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """{"clip_settings": {...}} and, when a setting changed or could not be checked, "warning"."""
    was, now = before["values"], after["values"]
    both_listed = before["listed"] is not None and after["listed"] is not None
    failed = before["failed"] | after["failed"]
    changed: List[Dict[str, Any]] = []
    file_changes: List[Dict[str, Any]] = []
    other: List[Dict[str, Any]] = []
    not_checked: List[Dict[str, Any]] = []
    not_offered: List[str] = []
    compared = 0
    for name in SETTINGS:
        old, new = was.get(name), now.get(name)
        listed = both_listed and (name in before["listed"] or name in after["listed"])
        if both_listed and not listed and name not in failed and _blank(old) and _blank(new):
            not_offered.append(name)
        elif old is None or new is None:
            when = "before or after" if old is None and new is None else "before" if old is None else "after"
            entry = {"property": name, "reason": f"Resolve gave no value for it {when} the replace"}
            if old is not None:
                entry["before"] = old
            if new is not None:
                entry["after"] = new
            not_checked.append(entry)
        else:
            compared += 1
            if _same(old, new):
                continue
            row = {"property": name, "before": old, "after": new}
            if _follows_file(name, was, now):
                file_changes.append(row)
            elif name in PERSON_SETTINGS:
                changed.append(row)
            elif _blank(old):
                other.append(row)  # there was nothing to lose; the new file brought a value
            else:
                changed.append({**row, "may_come_from_file": True})
    if both_listed:
        for name in sorted((before["listed"] | after["listed"]) - set(SETTINGS), key=str):
            old, new = was.get(name), now.get(name)
            if name in failed:
                not_checked.append({"property": name, "reason": "Resolve's answer could not be read"})
            elif not _same(old, new):
                (file_changes if name in FILE_FACTS else other).append(
                    {"property": name, "before": old, "after": new})
    report: Dict[str, Any] = {
        "status": "changed" if changed else "not_fully_checked" if not_checked or not both_listed else "unchanged",
        "changed": changed, "not_checked": not_checked, "settings_compared": compared,
        "file_changes": file_changes, "other_changes": other,
    }
    if not_offered:
        report["not_offered"] = not_offered
    if not both_listed:
        report["not_listed"] = ("Resolve did not list the clip's properties before and after, "
                                "so only the settings named here were compared.")
    out: Dict[str, Any] = {"clip_settings": report}
    warning = _warning(changed, not_checked, both_listed)
    if warning:
        out["warning"] = warning
    return out


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _same(old: Any, new: Any) -> bool:
    return old == new or (old is not None and new is not None and str(old).strip() == str(new).strip())


def _follows_file(name: str, was: Dict[str, Any], now: Dict[str, Any]) -> bool:
    """Whether the value was, and still is, only a copy of a fact about the file."""
    def copies(values: Dict[str, Any]) -> bool:
        value = values.get(name)
        if _blank(value):
            return False
        if name in ("Clip Name", "Reel Name"):
            return str(value).strip() in str(values.get("File Name") or "")
        if name in ("In", "Out"):
            return _same(value, values.get("Start TC" if name == "In" else "End TC"))
        return False
    return copies(was) and copies(now)


def _said(value: Any) -> str:
    if _blank(value):
        return "blank"
    text = repr(value)
    return text if len(text) <= 120 else text[:117] + "..."


def _warning(changed: List[Dict[str, Any]], not_checked: List[Dict[str, Any]], listed: bool) -> Optional[str]:
    parts = []
    if changed:
        rows = "; ".join(
            f"{row['property']} was {_said(row['before'])}, now {_said(row['after'])}"
            + (" (may be the new file's own value)" if row.get("may_come_from_file") else "") for row in changed)
        parts.append(f"The replace changed {len(changed)} clip setting{'s' if len(changed) > 1 else ''}: {rows}. "
                     "Nothing was put back.")
    if not_checked:
        rows = ", ".join(row["property"] + (f" (was {_said(row['before'])})" if "before" in row else "")
                         for row in not_checked)
        parts.append(f"Could not be checked, so may have changed: {rows}.")
    if not listed:
        parts.append("Resolve did not list all of the clip's properties, so other changes may be missing here.")
    return " ".join(parts) or None
